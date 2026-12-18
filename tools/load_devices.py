#!/usr/bin/env python3
"""Load e-readers sent to creators from the vendor order sheet (CSV).

    ./venv/bin/python tools/load_devices.py orders.csv            # dry run
    ./venv/bin/python tools/load_devices.py orders.csv --apply

The sheet has names but no creator addresses, so a row is matched on the full
name only, and only if exactly one creator has it. People ordered under
another name go in `data/device-names.json` ({"name on the sheet": creator id,
or null for someone who isn't a creator}) once a person has checked them.
Everyone else is listed and left out — never matched on a first name.

Each run replaces every device on file with the sheet's. Cancelled orders are
skipped; a returned one is kept at $0 (it went back into stock); replacements
count, since they were bought. Shipping addresses are never read or stored.
"""

import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Creator, Device, db  # noqa: E402

NAMES = os.path.join("data", "device-names.json")


def key(name):
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z ]", "", plain).split())


def plan(rows, names=None):
    """({"load": [...], "held": [...], "not_creators": [...], "cancelled": n})"""
    names = {key(k): v for k, v in (names or {}).items()}
    by_name = {}
    for c in Creator.query.all():
        by_name.setdefault(key(c.name), []).append(c)
    out = {"load": [], "held": [], "not_creators": [], "cancelled": 0}
    for r in rows:
        who = key(f"{r['First name']} {r['Last name']}")
        status = (r.get("Status") or "").strip()
        if status.lower() == "cancelled":
            out["cancelled"] += 1
            continue
        cents = 0 if status.lower() == "returned" else round(float(r["Total cost"] or 0) * 100)
        item = {"name": f"{r['First name']} {r['Last name']}".strip(), "cents": cents,
                "sent_on": date.fromisoformat(r["Sent"]), "product": r["Product"], "status": status}
        if who in names:
            creator = db.session.get(Creator, names[who]) if names[who] else None
            if creator is None:
                out["not_creators"].append(item)
                continue
        else:
            found = by_name.get(who, [])
            if len(found) != 1:
                out["held"].append(item)
                continue
            creator = found[0]
        out["load"].append({**item, "creator": creator})
    return out


def apply(result):
    Device.query.delete()
    for i in result["load"]:
        db.session.add(Device(creator_id=i["creator"].id, sent_on=i["sent_on"], product=i["product"],
                              cost_cents=i["cents"], status=i["status"]))
    db.session.commit()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sheet")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app import app
    with app.app_context(), open(args.sheet, encoding="utf-8-sig") as handle:
        names = json.load(open(NAMES)) if os.path.exists(NAMES) else {}
        result = plan(csv.DictReader(handle), names)
        for label in ("load", "held", "not_creators"):
            items = result[label]
            print(f"{label}: {len(items)} rows, ${sum(i['cents'] for i in items) / 100:,.2f}")
            if label != "load":
                for i in items:
                    print(f"    {i['name']}  {i['sent_on']}  ${i['cents'] / 100:,.2f}")
        print(f"cancelled: {result['cancelled']}; creators with a device: "
              f"{len({i['creator'].id for i in result['load']})}")
        if args.apply:
            apply(result)
            print("Loaded.")
        else:
            print("(dry run — nothing written. Re-run with --apply.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
