#!/usr/bin/env python3
"""The inputs to fully loaded CAC that live in Readwise's databases: who each
creator brought in (activated, and down the chain) and books we gifted them.

creatorwise has no production access, so this is the same hand-off as
refresh_all_referrals.py: write a query, somebody with access runs it, load
the result. Two of them, in this order:

    tools/refresh_cac.py --reach-sql FILE     run with query_readwise
    tools/refresh_cac.py --load-reach FILE [--apply]
    tools/refresh_cac.py --books-sql FILE     run with query_bookstore
    tools/refresh_cac.py --load-books FILE [--apply]

The reach result also says which Readwise account is whose (kept in
`data/creator-accounts.json`), which the books query needs: the bookstore
knows accounts, not addresses. Results hold creator ids and counts only.

Both results end in a checksum row (id 0) and are refused if the rows don't
add up to it. A refused file is fetched again, never patched.

Gifted = the whole order when it was paid with a company card (the
`company_cards` assumption), otherwise the store credit spent on it. Refunded
and test orders are left out. An address two creators share belongs to
neither, as for referrals.
"""

import argparse
import json
import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import costs  # noqa: E402
from models import Creator, CreatorEmail, GiftedBooks, Reach, db  # noqa: E402
from tools.refresh_all_referrals import RefusedFile, _day, _quote  # noqa: E402

ACCOUNTS = os.path.join("data", "creator-accounts.json")
ACTIVE_SECONDS = 120


def own_addresses():
    """[(creator id, address)], leaving out addresses two creators share."""
    held = {}
    for c in Creator.query.all():
        if c.email:
            held.setdefault(c.email.strip().lower(), set()).add(c.id)
    for e in CreatorEmail.query.all():
        held.setdefault(e.address.strip().lower(), set()).add(e.creator_id)
    return sorted((next(iter(ids)), a) for a, ids in held.items() if len(ids) == 1)


def reach_sql():
    credits = costs.credits()
    used = sorted({cid for rows in credits.values() for _day, cid in rows})
    names = ["all_time"] + [f"c{cid}_credited" for cid in used]
    tests = ["TRUE"] + [f"camp = {cid}" for cid in used]
    # Who is credited from when; the first campaign takes everyone before it.
    own = ",".join(f"({creator},{cid},DATE '{day or '2000-01-01'}')"
                   for creator, rows in sorted(credits.items()) for day, cid in rows) \
        or "(0,0,DATE '2000-01-01')"
    # Each cell is direct/direct activated/chain/chain activated.
    cells = ",\n ".join(
        "concat_ws('/', " + ", ".join(f"count(*) FILTER (WHERE {who} AND {test})"
                                      for who in ("d", "d AND a", "NOT d", "NOT d AND a"))
        + f") AS {name}" for name, test in zip(names, tests))
    blanks = ", ".join(["NULL"] * len(names))
    people = ",".join(f"({i},{_quote(a)})" for i, a in own_addresses())
    return f"""WITH RECURSIVE who(cid, email) AS (VALUES {people}),
own(cid, camp, since) AS (VALUES {own}),
acct AS (SELECT w.cid, u.id AS uid, p.id AS pid FROM who w
 JOIN auth_user u ON lower(u.email) = w.email JOIN main_profile p ON p.user_id = u.id),
edges AS (SELECT c.profile_id AS parent, x.redeemer_id AS child, x.redeemed_at AS at
 FROM bookwise_bookwiseinviteredemption x JOIN bookwise_bookwiseinvitecode c
 ON c.id = x.invite_code_id AND c.deleted_at IS NULL WHERE x.deleted_at IS NULL),
tree AS (SELECT a.cid, e.child, e.at AS origin, 1 AS depth FROM acct a JOIN edges e ON e.parent = a.pid
 UNION ALL SELECT t.cid, e.child, t.origin, t.depth + 1 FROM tree t JOIN edges e ON e.parent = t.child
 WHERE t.depth < 50 AND t.child NOT IN (SELECT pid FROM acct)),
seen AS (SELECT t.cid, t.depth = 1 AS d, EXISTS (SELECT 1 FROM bookwise_readingsession s
 WHERE s.bookwise_profile_id = t.child AND s.deleted_at IS NULL AND s.total_time_seconds > {ACTIVE_SECONDS}) AS a,
 (SELECT o.camp FROM own o WHERE o.cid = t.cid AND o.since <= t.origin ORDER BY o.since DESC, o.camp DESC LIMIT 1) AS camp FROM tree t)
SELECT coalesce(cid, 0) AS cid, NULL AS accounts, {cells} FROM seen GROUP BY ROLLUP (cid)
UNION ALL SELECT -1, (SELECT string_agg(cid || ':' || uid, ',' ORDER BY cid, uid) || '=' || count(*) || '/' || sum(uid) FROM acct), {blanks}
ORDER BY 1 LIMIT 10000
"""


def books_sql(today, accounts, cards):
    if not cards:
        raise SystemExit("no company cards set: --set company_cards=1234,5678")
    ends = [c.ends_on for c in costs.history() if c.ends_on and c.ends_on < today] + [today]
    cells, start = [], None
    for end in ends:
        since = f"day > DATE '{start}' AND " if start else ""
        span = f"{since}day <= DATE '{end}'"
        cells.append(f"count(*) FILTER (WHERE {span}) || '/' || "
                     f"coalesce(sum(cents) FILTER (WHERE {span}), 0) AS b_{end:%Y%m%d}")
        start = end
    cells = ", ".join(cells)
    people = ",".join(f"({c},{u})" for c, u in accounts)
    return f"""WITH who(cid, uid) AS (VALUES {people}),
gifts AS (SELECT w.cid, o.created::date AS day, CASE WHEN o.last_4 IN ({','.join(_quote(c) for c in cards)})
 THEN (SELECT sum(p.total_price_in_cents) FROM fulfillment_purchaseorder p
  WHERE p.order_id = o.id AND NOT p.is_removed AND NOT p.is_test_order)
 ELSE o.store_credit_applied_cents END AS cents
 FROM who w JOIN auth_user u ON u.readwise_user_id = w.uid JOIN fulfillment_bookstoreorder o ON o.user_id = u.id
 WHERE NOT o.is_removed AND o.refunded_at IS NULL),
kept AS (SELECT * FROM gifts WHERE cents > 0)
SELECT cid, {cells} FROM kept GROUP BY cid UNION ALL SELECT 0, {cells} FROM kept ORDER BY 1 LIMIT 10000
"""


def parse(data, size):
    """({column: {creator id: (numbers)}}, accounts text). Every column must
    add up to the checksum row."""
    columns = list(data["columns"])
    rows = [dict(zip(columns, r)) for r in data["rows"] if len(r) == len(columns)]
    if len(rows) != len(data["rows"]):
        raise RefusedFile("a row has the wrong number of values")
    ids = [int(r["cid"]) for r in rows]
    if len(set(ids)) != len(ids) or 0 not in ids:
        raise RefusedFile("a creator appears twice, or the checksum row is missing")
    accounts = next((r["accounts"] for r in rows if int(r["cid"]) == -1), None)
    out = {}
    for name in columns:
        if name in ("cid", "accounts"):
            continue
        cells = {}
        for r in rows:
            if int(r["cid"]) == -1:
                continue
            try:
                cells[int(r["cid"])] = tuple(int(x) for x in str(r[name]).split("/"))
            except ValueError:
                raise RefusedFile(f"{name}: {r[name]!r} isn't a count")
        total = cells.pop(0)
        if any(len(v) != size for v in cells.values()) or len(total) != size or \
                tuple(map(sum, zip(*cells.values()))) != total:
            raise RefusedFile(f"{name}: the rows don't add up to the total row")
        out[name] = cells
    return out, accounts


def parse_accounts(text):
    body, _, tail = (text or "").partition("=")
    pairs = [tuple(int(x) for x in p.split(":")) for p in body.split(",") if p]
    if tail != f"{len(pairs)}/{sum(u for _c, u in pairs)}":
        raise RefusedFile("the account list doesn't add up")
    return pairs


def load_reach(cells, today):
    Reach.query.delete()
    for name, rows in cells.items():
        campaign_id = None if name == "all_time" else int(re.match(r"c(\d+)_", name)[1])
        for cid, (d, da, c, ca) in rows.items():
            if d or c:
                db.session.add(Reach(creator_id=cid, campaign_id=campaign_id, direct=d, direct_active=da,
                                     chain=c, chain_active=ca, measured_at=today))
    db.session.commit()


def load_books(cells, today):
    GiftedBooks.query.delete()
    start = None
    for name in sorted(cells):
        end = _day(name[2:])
        for cid, (orders, cents) in cells[name].items():
            if orders:
                db.session.add(GiftedBooks(creator_id=cid, window_from=start, window_to=end, orders=orders,
                                           cents=cents, measured_at=today))
        start = end + timedelta(days=1)
    db.session.commit()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    step = parser.add_mutually_exclusive_group(required=True)
    for flag in ("--reach-sql", "--load-reach", "--books-sql", "--load-books"):
        step.add_argument(flag, metavar="FILE")
    step.add_argument("--set", nargs="+", metavar="KEY=VALUE", help="save cost assumptions")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    today = date.today()

    from app import app
    with app.app_context():
        if args.set:
            clean, errors = costs.check(dict(p.split("=", 1) for p in args.set))
            if errors:
                print("\n".join(errors))
                return 2
            costs.save(clean)
            print(f"Saved: {', '.join(clean)}")
            return 0
        if args.reach_sql:
            with open(args.reach_sql, "w") as handle:
                handle.write(reach_sql())
            print(f"Query written to {args.reach_sql} — run it with query_readwise")
            return 0
        if args.books_sql:
            cards = [c for c in costs.assumptions().get("company_cards", "").split(",") if c]
            with open(args.books_sql, "w") as handle:
                handle.write(books_sql(today, json.load(open(ACCOUNTS)), cards))
            print(f"Query written to {args.books_sql} — run it with query_bookstore")
            return 0
        try:
            if args.load_reach:
                cells, text = parse(json.load(open(args.load_reach)), 4)
                accounts = parse_accounts(text)
            else:
                cells, _ = parse(json.load(open(args.load_books)), 2)
        except RefusedFile as refused:
            print(f"REFUSED: {refused}\nRun the query again and save its result again; "
                  f"don't edit the file by hand.")
            return 2
        for name, rows in cells.items():
            print(f"{name}: {len([v for v in rows.values() if any(v)])} creators, "
                  f"{'/'.join(str(sum(x)) for x in zip(*rows.values()))}")
        if not args.apply:
            print("(dry run — nothing written. Re-run with --apply.)")
            return 0
        if args.load_reach:
            load_reach(cells, today)
            with open(ACCOUNTS, "w") as handle:
                json.dump(accounts, handle)
        else:
            load_books(cells, today)
        print("Loaded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
