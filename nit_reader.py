#!/usr/bin/env python3
"""nit-reader - turn an Indian tender notice (NIT) into one structured record.

Tender notices arrive as 40 to 100 page PDFs where the five numbers that decide
whether a bid is even possible (estimated cost, EMD, turnover bar, submission
deadline, opening time) sit in tables that look different on every portal.

This reads the notice text, pulls those fields out, and checks them against a
contractor profile. Output is JSON so it can feed a CRM, a sheet or an alert.

    python3 nit_reader.py nit_esic_warangal.txt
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

INLINE_SAMPLES = {
    "warangal": "\u0c15\u0c3e\u0c30\u0c4d\u0c2e\u0c3f\u0c15 \u0c30\u0c3e\u0c1c\u0c4d\u0c2f \u0c2c\u0c40\u0c2e\u0c3e \u0c38\u0c02\u0c38\u0c25\n\n\u0c15\u0c3e\u0c30\u0c4d\u0c2e\u0c3f\u0c15 \u0c2e\u0c30\u0c4d\u0c2e\u0c2f\u0c41 \u0c09\u0c2a\u0c3e\u0c27\u0c3f \u0c2e\u0c02\u0c24\u0c4d\u0c30\u0c3f\u0c24\u0c4d\u0c35 \u0c36\u0c3e\u0c16,\n\u0c2d\u0c3e\u0c30\u0c24\u0c4d \u0c24\u0c4d\u0c30\u0c30\u0c2d\u0c41\u0c24\u0c4d\u0c35 \u0c02\n\u0915\u0930\u094d\u092e\u091a\u093e\u0930\u0940 \u0930\u093e\u091c\u094d\u092f \u092c\u0940\u0930\u094d\u093e \u0928\u093f\u0917\u0930\u094d\n(\u0936\u094d\u0930\u0930\u094d \u090f\u0935\u0902 \u0930\u094b\u091c\u0917\u093e\u0930 \u0930\u094d\u0902\u0924\u094d\u0930\u093e\u0932\u092f,\u092d\u093e\u0930\u0924 \u0938\u0930\u0915\u093e\u0930 )\nEMPLOYEES\u2019 STATE INSURANCE CORPORATION\n(Ministry of Labour & Employment, **Govt. of India**)\n\n\u0c24\u0c4d\u0c30\u0c2a\u0c3e\u0c02\u0c24\u0c40\u0c2f \u0c15\u0c3e\u0c30\u0c3e\u0c2f \u0c32\u0c2f\u0c02/\u0915\u094d\u0937\u0947\u0924\u094d\u0930\u0940\u092f \u0915\u093e\u092f\u093e\u092e\u0932\u092f/Regional office\n\n5-9-23, \u0c39\u0c3f\u0c32\u0c4d\u200c\u0c2b\u0c4b\u0c30\u0c4d\u0c1f\u0c4d\u0c30\u0c4b\u0c21\u0c4d, \u0c06\u0c26\u0c30\u0c4d\u0c1f\u0c36 \u0c4d\u200c\u0c28\u0c17\u0c30\u0c4d\u0c1f, \u0c39\u0c48\u0c26\u0c30\u0c3e\u0c2c\u0c3e\u0c26\u0c4d-500063\n5-9-23, \u0928\u093f\u0932\u092b\u094b\u0930\u094d\u092e \u0930\u094b\u0921, \u0906\u0926\u0930\u094d\u092e\u093f\u0917\u0930, \u093f\u0948\u0926\u0930\u093e\u092c\u093e\u0926 -500063\n5-9-23, Hillfort Road, Adarshnagar, Hyderabad-500063\nPhone: 040-23232356/57/58/59\nEmail: rd-telangana@esic.gov.in\nWeb site: www.esic.gov.in/\n\n## NOTICE INVITING TENDER (NIT)\n\n**Certified that NIT contains 1 to 103 pages with up-to-date correction slips.**\n\n| Notice Inviting e-Tender No. | 10/2026-27/PMD/RO-HYD/TG/ARM/C-4 |\n| --- | --- |\n| **Name of Work** | Annual Repair and Maintenance (ARM) of Civil works of ESIS Hospital, Warangal for a period of one year. |\n| **Estimated Cost** | **\u20b9 26,70,003/-** |\n| **Earnest Money Deposit (EMD)** | **\u20b9 53,400/-** |\n| **Security Deposit** | **2.5% of the Tendered Value** |\n| **Time Allowed** | **12 Months** |\n| **Date of Start of Bid Submission** | **17.12.2026 at 09.00 AM** |\n| **Date of Pre bid Meeting** | **24.12.2026 at 11.00 AM** |\n| **Link for attending pre bid meeting online** | https://meet.mgovcloud.in/kngyProC2e or Meeting ID: 1875475422, Password: f89eGJ |\n| **Last Date & Time for Submission of Bids** | **31.12.2026 at 04.00 PM** |\n| **Date & Time of Opening of Technical Bids** | **01.01.2027 at 04.00 PM** |\n| **Date & Time of Opening of Financial Bids** | **Will be intimated to technically qualified Bidders in due course.** |\n\n## Executive Engineer (Civil) Regional Director ESIC-RO-HYDERABAD ESIC-RO-HYDERABAD\n\n1\n\n",
    "sanathnagar": "e-Tender For NOTICE INVITING TENDER (NIT)\n\n| Notice Inviting e-Tender No. | | W-17013/8/2026-PMD, Comp No. 1590537 |\n| --- | --- | --- |\n| | Name of Work | Annual Repairs and Maintenance ARM of (Civil) Works of ESIC Medical College & Hospital and Staff Quarters at ESIC MCH Sanathnagar Hyderabad for the year 2026\u201327(One year) |\n| | Estimated Cost | Rs.4,10,81,968-00 |\n| Earnest Money Deposit (EMD) | | Rs.8,21,639-00 |\n| | Security Deposit | 2.5% of the Tendered Value |\n| Time Allowed(for return of SD) | | 12 Months after completion of contract. |\n| Date of Start of Bid Submission | | 22.05.2026, 3:00 PM |\n| Last Date & Time for Submission of Bids | | 12.06.2026, 3:00 PM |\n| Date & Time of Opening of Technical Bids | | 15.06.2026, 11:00 AM |\n| Date ,Time and address of Pre bid meeting | in Hybrid mode | 28.05.2026, 11:00 AM, ESIC, Medical College & Hospital, Sanathnagar, Hyderabad |\n| Date & Time of Opening of Financial Bids | | Will be intimated to technically qualified bidders in due course of time. |\n| Submission of hard copies of EMD | | The original EMD should be submitted in the PMD, ESIC, Medical College & Hospital, Sanathnagar, Hyderabad up to 03:00 PM on 12/06/2026 |\n| Experience Affidavit, Undertaking and other documents to the t Medical Tenderer. | Certificates, Registration College & Hospital | certificates, To be submitted during office hours within a week from the date of opening of Financial Bid. In case the last day by the Lowest happens to be closed holiday, these documents shall be submitted on next working day. |\n\n### Pre Bid Meeting link Schedule on 28.05.2026 @ 11: 00 AM https://esicmhhyd.webex.com/esicmhhyd/j.php?MTID=mb0ad8aa66c3ac68224f00ccf 3be663f8\n\nNOTICE INVITING e-TENDER\n\nNIT No.W-17013/8/2026-PMD,CompNo.1590537 Name of Work: Annual Repairs and Maintenance ARM of (Civil) Works of ESIC Medical College, Hospital and Staff Quarters at ESIC MCH Sanathnagar Hyderabad for the year 2026\u2013 27(One year). INDEX\n\n| Sl. No. | CONTENTS | Page No. |\n| --- | --- | --- |\n| 1 | NIT Particulars and Index | 1-2 |\n| 2 | Information & Instructions to bidders for e-tendering | 3-11 |\n| 3 | Notice Inviting e-Tender | 12-14 |\n| 4 | Integrity Pact | 15-21 |\n| 5 | Form of Undertaking | 22 |\n| 6 | Percentage rate Tender/Percentage rate Tender & Contract for Works (CPWD Form- 7/8) | 23-24 |\n| 7 | Proforma of Schedule A to F | 25-29 |\n| 8 | Additional and Special Conditions for Execution of Work | 30-34 |\n| 9 | Particular Specifications for Civil Work | 35-36 |\n| 10 | Special Conditions for Procurement of Cement | 37 |\n| 11 | Complaint Registration Form | 38-39 |\n| 12 | Checklist of Documents to be attached with Tender | 40 |\n| 13 | Form of Performance Security (Bank Guarantee) | 41 |\n| 14 | Form of Earnest Money (Bank Guarantee) | 42 |\n| 15 | Technical Bid Format A,B,C,D& E | 43-48 |\n",
    "jorbagh": "GOVERNMENT OF INDIA MINISTRY OF ENVIRONMENT, FOREST& CLIMATE CHANGE CIVIL CONSTRUCTION UNIT\n\nNIT No.: 20/e-NIT/EE/CED-I/CCU/2025-26 (Recall)\n\n#### Notice Inviting e-Tender\n\nName of Work: - Modification of existing 5 cabins at 3rd & 6th floors of Vayu wing, Construction of roof top morcha, Providing polycarbonate sheet and concertina coil at existing compound wall and Automation/ Motorized operation existing entry & exit gate no. 2,3 & 6 at IPB, MoEF&CC, Jor Bagh, New Delhi. (SH: Civil & Electrical Works)\n\nEstimated Cost: - Rs. 63,09,958/-\n\nEMD Cost: - Rs. 1,26,199/-(March, 2026)\n\nISSUED BY EXECUTIVE ENGINEER, CED-I, CCU, MoEF&CC\n\nINDEX\n\n| --- | --- | --- |\n| Name of work | : Modification of existing 5 cabins at 3rd & 6th floors of Vayu wing, Construction of roof top morcha, Providing polycarbonate sheet and compound wall and Automation/ existing entry & exit gate MoEF&CC, Jor Bagh, New Electrical Works) | concertina coil at existing Motorized operation no. 2,3 & 6 at IPB, Delhi. (SH: Civil & |\n| NIT No | : 20/e-NIT/EE/CED-I/CCU/2025-26 (Recall) | |\n| Estimated Cost | : Rs 63,09,958/- (Civil: Rs. 51,24,184/- +Electrical: 11,85,774/-)/- | |\n| Amount of Earnest Money Deposit | : Rs. 1,26,199/- | |\n| Last date of submission of bid | : 27.03.2026 | |\n| To be filled by EMD receiving Executive Engineer | | |\n| Name of contractor | : | |\n| Form of EMD | : | |\n| Amount of Earnest Money Deposit | : | |\n| Date of Submission of EMD | : | |\n",
}


SAMPLES = {
    "warangal": dict(estimated_cost=2670003, emd=53400,
                     nit_no="10/2026-27/PMD/RO-HYD/TG/ARM/C-4",
                     bid_end="2026-12-31T16:00:00", technical_open="2027-01-01T16:00:00"),
    "jorbagh": dict(estimated_cost=6309958, emd=126199, bid_end="2026-03-27T00:00:00"),
    "sanathnagar": dict(estimated_cost=41081968, emd=821639,
                        bid_end="2026-06-12T15:00:00"),
}


def selftest():
    """Parse the three header excerpts below and check the numbers."""
    failures = 0
    for name, expected in SAMPLES.items():
        record = parse(INLINE_SAMPLES[name])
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
