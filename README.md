# nit-reader

Indian tender notices (NITs) are 40 to 100 page PDFs, and every department formats them differently. The five numbers that decide whether a bid is even possible - estimated cost, EMD, turnover bar, submission deadline, opening time - sit in tables that move around from portal to portal.

This reads the notice and turns it into one record, then checks it against a contractor profile. Output is JSON, or a CSV row per tender for a folder full of them.

## What it handles

- PDF (through `pdftotext`) or plain text.
- Money the way Indian tenders write it: `Rs.4,10,81,968-00`, `₹ 26,70,003/-`, `Rs. 63,09,958/-`.
- Dates the way they write those too: `12.06.2026, 3:00 PM`, `31.12.2026 at 04.00 PM`, `27.03.2026`.
- Tables exported as markdown, with `**bold**` and empty cells.
- Label rows where the value is inline, and the layouts where the label and value end up in different blocks.

## Real output

Three public NITs downloaded on 25 December 2026, run with `--today 2026-12-25`:

| Notice | Estimated cost | EMD | Bid closes | Days left |
| --- | --- | --- | --- | --- |
| ESIC Hospital Warangal, ARM civil, 1 year | Rs 26,70,003 | Rs 53,400 | 31 Dec 2026, 4:00 PM | 6 |
| ESIC MCH Sanathnagar Hyderabad, ARM civil, 2026-27 | Rs 4,10,81,968 | Rs 8,21,639 | 12 Jun 2026, 3:00 PM | closed |
| MoEF&CC Jor Bagh New Delhi, cabins and civil works | Rs 63,09,958 | Rs 1,26,199 | 27 Mar 2026 | closed |

All three came out at exactly 2% EMD on estimated cost, which is the CPWD norm, so the numbers can be checked against each other.

```
$ python3 nit_reader.py nit_esic_warangal.txt --today 2026-12-25
NIT                10/2026-27/PMD/RO-HYD/TG/ARM/C-4
Work               Annual Repair and Maintenance (ARM) of Civil works of ESIS Hospital, Warangal for a period of one year
Estimated cost     Rs 2,670,003
EMD                Rs 53,400
Bid closes         31 Dec 2026, 04:00 PM
Technical opening  01 Jan 2027, 04:00 PM
Days left          6
EMD as % of cost   2.00%
Turnover bar       Rs 1,335,002
```

With a contractor profile it answers the question a bid team actually asks:

```
$ python3 nit_reader.py nit_esic_warangal.txt --profile profile.json --json
{
  "bid_end": "2026-12-31T16:00:00",
  "checks": {
    "days_to_deadline": 6,
    "deadline_passed": false,
    "emd_affordable": true,
    "emd_percent_of_cost": 2.0,
    "turnover_ok": true
  },
  "eligibility": {
    "solvency_required": 1068001,
    "turnover_required": 1335002
  },
  "emd": 53400,
  "estimated_cost": 2670003,
  "nit_no": "10/2026-27/PMD/RO-HYD/TG/ARM/C-4",
  "period": "12 Months",
  "security_deposit": "2.5% of the Tendered Value",
  "technical_open": "2027-01-01T16:00:00"
}
```

And a folder at once, soonest deadline first:

```
$ python3 nit_reader.py --batch ./tenders --today 2026-12-25
file,nit_no,work,estimated_cost,emd,bid_end,days_left,turnover_required
nit_esic_warangal.txt,10/2026-27/PMD/RO-HYD/TG/ARM/C-4,Annual Repair and Maintenance (ARM) of Civil works of ESIS Hospital; Warangal,2670003,53400,2026-12-31 16:00,6,1335002
nit_esic_sanathnagar.txt,W-17013/8/2026-PMD; Comp No. 1590537,Annual Repairs and Maintenance ARM of (Civil) Works of ESIC Medical College,41081968,821639,2026-06-12 15:00,-196,20540984
nit_moef_jorbagh.txt,20/e-NIT/EE/CED-I/CCU/2025-26 (Recall),Modification of existing 5 cabins at 3rd & 6th floors of Vayu wing,6309958,126199,2026-03-27 00:00,-273,
```

## Run it

```
python3 nit_reader.py tender.pdf
python3 nit_reader.py tender.txt --json
python3 nit_reader.py --batch ./tenders --profile profile.json
python3 nit_reader.py --selftest
```

`profile.json` takes `annual_turnover`, `emd_limit` and `largest_similar_work`, all in rupees.

No dependencies beyond the standard library. `pdftotext` (poppler-utils) is only needed for PDF input.

## What it does not do

- It does not guess. If a notice states the deadline only in prose, or the EMD is only in an annexure, the field comes back `null` rather than a number that looks right.
- It does not log in to portals or scrape listings. It reads the document you already have.
- The eligibility extraction is a starting point: it pulls the turnover bar, similar-work values and solvency amount when they are written in one line. A full compliance map needs the clause text, not just the number.
- Tested on CPWD, ESIC and MoEF&CC style notices. A new department's format usually needs one more label variant in `FIELDS`.

`--selftest` parses the header excerpts of those three public NITs, embedded at the bottom of `nit_reader.py`, and checks the numbers above.
