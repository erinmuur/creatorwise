"""Fully loaded CAC: what a creator really cost, over who they brought in.

cost  = fees + device share + gifted books + Erin's time
CAC   = cost / referrals: direct ones + everyone those people went on to invite

Per referral, not per activated user (Erin, 2026-12-18). The direct-only figure
is shown beside it, and activated users are still counted, but not divided by.

`Campaign.cac_for` / `blended_cac` are fees alone over the same all-in
referrals (Erin, 2026-12-18). This module adds the other costs. Agreed on 2026-12-18 from Erin's call
with the director of operations:

- **A campaign counts only creators who posted for it** (Erin, 2026-12-18):
  their costs and their people. "Joined" below means posted. Organic Plugs
  isn't a campaign here: nobody is recruited or paid for it.
- **A referral belongs to one campaign** (Erin, 2026-12-18): the latest one the
  creator had posted for when the person signed up, until they post for the
  next. Before any post, it's the first campaign they go on to post for. See
  `credits`; tools/refresh_cac.py counts by it. Campaign dates don't enter
  into it, so campaigns and "didn't post" add up to the overall figure.
  People from a recruited creator's unprompted posts are organic: left out of
  both, but in that creator's lifetime figure.
- **Device**: split over the campaigns they joined from the one running (or
  next) when it was sent. Always adds up to 100% — one campaign takes it all,
  and a second one re-splits it. Even by default; `device_first_share` gives
  the first campaign a bigger part and divides the rest evenly.
- **Books**: by date. A gift belongs to the first campaign they joined that
  hadn't ended yet, so everything before their first campaign counts in it.
- **Time**: each campaign has its own minutes per creator who joined it, as
  Erin gave them. `onboarding_minutes`, blank unless wanted, replaces that in
  a creator's own first campaign, for when new people take longer.
- **The Stickers Beta isn't counted** (Erin, 2026-12-18): it wasn't meant to
  recruit users. What would fall to it (its time, books bought during it, its
  share of a device) is left out of every figure, not moved to a later one.
- Devices and books for someone who never posted, and time on anyone who opted
  in to a campaign without posting for it, belong to no campaign but still
  count in the total: `Model.unassigned`.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import NamedTuple

from models import (Campaign, CostAssumption, Creator, Device, GiftedBooks,
                    Payment, Reach, db)

OPTED_IN = ("opted_in", "briefed", "content_delivered", "no_show")   # not wave_2: deferred to the next
POSTED = ("content_delivered",)
KINDS = ("fees", "device", "books", "time")

# key -> (label, kind). Per-campaign minutes are "minutes:<slug>".
FIELDS = {
    "hourly_rate": ("Your hourly rate", "money"),
    "onboarding_minutes": ("Minutes per brand-new creator (blank: same as the campaign's)", "number"),
    "device_first_share": ("Device cost to the first campaign (blank: even split)", "percent"),
    "target_cac": ("Target per activated user", "money"),
    "company_cards": ("Company cards (last 4)", "cards"),
}


NOT_COUNTED = ("bookwise-stickers-beta",)


def history():
    """Every campaign creators were recruited for, oldest first."""
    return sorted((c for c in Campaign.query.all() if not c.is_organic),
                  key=lambda c: (c.starts_on or date.max, c.id))


def campaigns():
    """The ones CAC is worked out for."""
    return [c for c in history() if c.slug not in NOT_COUNTED]


def credits():
    """{creator id: [(date, campaign id)]}, oldest first: from which day each
    campaign they posted for is credited with the people they bring in. The
    first has no date: it takes everyone before it too. A campaign whose posts
    are all undated counts from its own start.

    Organic Plugs takes part, so what somebody's unprompted posts brought in
    isn't credited to the campaign they were recruited for later. Someone with
    unprompted posts alone keeps the date: if we recruited them, whoever they
    brought in before it is "didn't post"."""
    out = {}
    organic = {c.id for c in Campaign.query.all() if c.is_organic}
    order = sorted(campaigns() + [c for c in Campaign.query.all() if c.is_organic],
                   key=lambda c: (c.starts_on or date.max, c.id))
    for creator in Creator.query.all():
        posted = {p.campaign_id for p in creator.participations if p.status in POSTED}
        rows = []
        for i, c in enumerate(order):
            if c.id in posted:
                days = [u.posted_on for u in creator.all_pieces if u.campaign_id == c.id and u.posted_on]
                rows.append((min(days, default=c.starts_on) or date.max, i, c.id))
        if rows:
            rows.sort()
            dated = [(day, cid) for day, _i, cid in rows]
            if any(cid not in organic for _day, cid in dated):
                dated[0] = (None, dated[0][1])
            out[creator.id] = dated
    return out


# --- assumptions ---------------------------------------------------------------

def assumptions():
    """{key: text} as saved."""
    return {a.key: a.value for a in CostAssumption.query.all() if a.value not in (None, "")}


def editable():
    """[(key, label, kind)] in the order the page shows them."""
    out = [("hourly_rate", *FIELDS["hourly_rate"])]
    out += [(f"minutes:{c.slug}", f"Minutes per creator, {c.name}", "number")
            for c in campaigns()]
    out += [(k, *FIELDS[k]) for k in ("onboarding_minutes", "device_first_share", "target_cac")]
    return out


def check(values):
    """(clean, errors). Blank clears a value; numbers must be sensible."""
    known = {k: (label, kind) for k, label, kind in editable()}
    known["company_cards"] = FIELDS["company_cards"]
    clean, errors = {}, []
    for key, raw in values.items():
        if key not in known:
            continue
        label, kind = known[key]
        text = str(raw or "").strip().lstrip("$").rstrip("%").strip()
        if not text:
            clean[key] = ""
            continue
        if kind == "cards":
            cards = [c.strip() for c in text.split(",") if c.strip()]
            if not all(len(c) == 4 and c.isdigit() for c in cards):
                errors.append(f"{label}: four digits each, separated by commas")
            clean[key] = ",".join(cards)
            continue
        try:
            number = float(text)
        except ValueError:
            number = -1
        limit = {"percent": 100, "money": 10000, "number": 6000}[kind]
        if not 0 <= number <= limit:
            errors.append(f"{label}: a number from 0 to {limit}")
            continue
        clean[key] = f"{number:g}"
    return clean, errors


def save(clean, now=None):
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    for key, value in clean.items():
        row = db.session.get(CostAssumption, key)
        if row is None:
            row = CostAssumption(key=key)
            db.session.add(row)
        if (row.value or "") != value:
            row.value, row.updated_at = value, now
    db.session.commit()


def assumption_rows():
    """For /api/data/payment-details, which carries live-site edits back."""
    return [{"key": a.key, "value": a.value,
             "updated_at": a.updated_at.isoformat() if a.updated_at else None}
            for a in CostAssumption.query.all()]


def merge_assumptions(conn, rows):
    """Take the server's value where it was edited later (see push_data.py)."""
    from payments import _sql_time, _when
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cost_assumptions'").fetchone():
        return 0
    taken = 0
    for row in rows:
        mine = conn.execute("SELECT updated_at FROM cost_assumptions WHERE key = ?",
                            (row["key"],)).fetchone()
        if mine and _when(mine[0]) >= _when(row.get("updated_at")):
            continue
        conn.execute("INSERT OR REPLACE INTO cost_assumptions (key, value, updated_at) "
                     "VALUES (?, ?, ?)", (row["key"], row["value"], _sql_time(row.get("updated_at"))))
        taken += 1
    conn.commit()
    return taken


# --- the calculation -------------------------------------------------------------

@dataclass
class Tally:
    """Costs in cents and the people they brought in."""
    fees: int = 0
    device: int = 0
    books: int = 0
    time: int = 0
    direct: int = 0
    direct_active: int = 0
    chain: int = 0
    chain_active: int = 0
    creators: int = 0

    def add(self, other):
        for name in Tally.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))
        return self

    @property
    def cost(self):
        return self.fees + self.device + self.books + self.time

    @property
    def signups(self):
        return self.direct + self.chain

    @property
    def active(self):
        return self.direct_active + self.chain_active

    @property
    def per_signup(self):
        return round(self.cost / self.signups) if self.signups else None

    @property
    def per_direct(self):
        return round(self.cost / self.direct) if self.direct else None


@dataclass
class Line(Tally):
    """One creator in one campaign."""
    creator: object = None
    joined: bool = False
    is_new: bool = False
    has_device: bool = False


class Refs(NamedTuple):
    """A referral count for display. all_in None: only the by-date count
    exists, for a campaign CAC leaves out or before the first measurement."""
    direct: int | None
    all_in: int | None = None
    note: str = ""


@dataclass
class Model:
    campaigns: list
    lines: dict                       # campaign id -> {creator id: Line}
    unassigned: Tally = field(default_factory=Tally)
    everyone: Tally = field(default_factory=Tally)   # all time, each person once
    organic: Tally = field(default_factory=Tally)    # creators we never recruited
    # creator id -> everything they've cost and everyone they've brought in,
    # posted or not. Adds up to `everyone` plus `organic`.
    lifetime: dict = field(default_factory=lambda: defaultdict(Tally))
    measured_at: object = None
    unprompted: dict = field(default_factory=dict)   # organic campaign id -> {creator id: Tally}
    posters: set = field(default_factory=set)        # creators some campaign is credited for

    # What the pages show. Each person is in one campaign and one creator's
    # count, so these add up; the by-date counts (Campaign.total_referrals)
    # overlap with Organic Plugs and don't.

    def campaign_refs(self, campaign):
        if self.measured_at and campaign.id in self.lines:
            t = self.total(campaign)
        elif self.measured_at and campaign.id in self.unprompted:
            t = Tally()
            for row in self.unprompted[campaign.id].values():
                t.add(row)
        else:
            return Refs(campaign.total_referrals)
        return Refs(t.direct, t.signups)

    def creator_refs(self, creator):
        """Everyone they've ever brought in, posted or not."""
        if not self.measured_at:
            return Refs(creator.total_referrals)
        t = self.lifetime.get(creator.id) or Tally()
        return Refs(t.direct, t.signups)

    def in_campaign(self, campaign, creators, by_date):
        """What these creators' posts brought one campaign. `by_date` is the
        older count, used where this one doesn't apply."""
        rows = self.lines.get(campaign.id, self.unprompted.get(campaign.id))
        if not self.measured_at or rows is None:
            return Refs(by_date)
        posted = [c for c in creators
                  if any(p.campaign_id == campaign.id and p.status in POSTED for p in c.participations)]
        if posted:
            found = [rows[c.id] for c in posted if c.id in rows]
            return Refs(sum(t.direct for t in found), sum(t.signups for t in found))
        if any(c.id in self.posters for c in creators):
            return Refs(None, None, "Counted toward the campaign they posted for")
        return Refs(by_date, None, "Signed up during this campaign. Not in its total, "
                                   "because the creator hasn't posted")

    def line(self, campaign, creator):
        return self.lines.get(campaign.id, {}).get(creator.id)

    def total(self, campaign, keep=None):
        out = Tally()
        for line in self.lines.get(campaign.id, {}).values():
            if keep is None or keep(line):
                out.add(line)
        return out

    def missing_fees(self, creator):
        """Campaigns they posted for whose fees aren't tracked yet, which
        makes their lifetime figure too low."""
        return [c for c in self.campaigns
                if self.line(c, creator) and not self.total(c).fees]

    def segments(self, campaign):
        """Like-for-like groups: people are cheaper the second time round."""
        groups = [
            ("New creators", lambda l: l.joined and l.is_new),
            ("Returning creators", lambda l: l.joined and not l.is_new),
            ("Sent a device", lambda l: l.joined and l.has_device),
            ("No device", lambda l: l.joined and not l.has_device),
        ]
        everyone = self.total(campaign).creators
        return [(label, t) for label, keep in groups
                if 0 < (t := self.total(campaign, keep)).creators < everyone]


def split(cents, n, first_share=None):
    """`cents` over n campaigns, adding up exactly. Evenly, or with
    `first_share` percent to the first and the rest divided evenly."""
    if n == 1:
        return [cents]
    if first_share is None:
        parts = [cents // n] * n
    else:
        first = round(cents * first_share / 100)
        parts = [first] + [(cents - first) // (n - 1)] * (n - 1)
    for i in range(cents - sum(parts)):
        parts[i % n] += 1
    return parts


def _open_on(joined, day):
    """The campaigns from the first one not over on `day`. Nothing later:
    the last one they joined, so the cost isn't lost — but never an uncounted
    one that was already over, which would drop it. Empty: no campaign's."""
    later = [c for c in joined if c.ends_on is None or c.ends_on >= day]
    return later or [c for c in joined[-1:] if c.slug not in NOT_COUNTED]


def build(values=None):
    """Work it all out. `values` overrides the saved assumptions, unsaved."""
    given = assumptions()
    given.update(values or {})

    def number(key):
        return float(given[key]) if given.get(key) not in (None, "") else None

    rate = number("hourly_rate") or 0
    share = number("device_first_share")
    order, counted = history(), campaigns()
    ids = {c.id for c in counted}
    model = Model(counted, {c.id: {} for c in order})

    def line(campaign_id, creator):
        rows = model.lines[campaign_id]
        if creator.id not in rows:
            rows[creator.id] = Line(creator=creator)
        return rows[creator.id]

    devices, gifts = defaultdict(list), defaultdict(list)
    for d in Device.query.all():
        devices[d.creator_id].append(d)
    for g in GiftedBooks.query.all():
        gifts[g.creator_id].append(g)

    organic_ids = {c.id for c in Campaign.query.all() if c.is_organic}
    model.unprompted = {cid: {} for cid in organic_ids}
    recruited, posted = set(), set()
    for creator in Creator.query.all():
        if any(p.campaign_id in ids for p in creator.participations):
            recruited.add(creator.id)
        status = {p.campaign_id: p.status for p in creator.participations}
        if any(s in POSTED and cid in ids | organic_ids for cid, s in status.items()):
            model.posters.add(creator.id)
        # Anyone who was in an uncounted campaign keeps its share out of the rest.
        joined = [c for c in order
                  if status.get(c.id) in (POSTED if c.id in ids else OPTED_IN)]
        if any(c.id in ids for c in joined):
            posted.add(creator.id)
        unposted, spare = 0, False
        for c in counted:
            if status.get(c.id) in OPTED_IN and c not in joined:
                unposted += round(rate * 100 * (number(f"minutes:{c.slug}") or 0) / 60)
        model.unassigned.time += unposted
        life = model.lifetime[creator.id]
        life.time += unposted
        for i, c in enumerate(joined):
            row = line(c.id, creator)
            row.joined, row.creators, row.is_new = True, 1, i == 0
            row.has_device = any(d.cost_cents for d in devices[creator.id])
            minutes = number("onboarding_minutes") if i == 0 else None
            if minutes is None:
                minutes = number(f"minutes:{c.slug}") or 0
            row.time = round(rate * 100 * minutes / 60)
        for d in devices[creator.id]:
            targets = _open_on(joined, d.sent_on)
            if not targets:
                model.unassigned.device += d.cost_cents
                life.device += d.cost_cents
                spare = True
                continue
            for c, cents in zip(targets, split(d.cost_cents, len(targets), share)):
                line(c.id, creator).device += cents
        for g in gifts[creator.id]:
            targets = _open_on(joined, g.window_to)
            if not targets:
                model.unassigned.books += g.cents
                life.books += g.cents
                spare = True
            else:
                line(targets[0].id, creator).books += g.cents
        if unposted or spare:
            model.unassigned.creators += 1

    for p in Payment.query.all():
        if p.campaign_id in ids and p.creator:
            line(p.campaign_id, p.creator).fees += p.total_cents

    reach = Reach.query.all()
    # What recruited creators' unprompted posts brought in: organic, not theirs
    # as a recruit.
    unprompted = {r.creator_id: r for r in reach
                  if r.campaign_id in organic_ids and r.creator_id in recruited}
    for r in reach:
        model.measured_at = max(filter(None, (model.measured_at, r.measured_at)), default=None)
        people = Tally(direct=r.direct, direct_active=r.direct_active,
                       chain=r.chain, chain_active=r.chain_active)
        if r.campaign_id is None:
            # Organic creators cost nothing, so their people would only
            # flatter the total: kept apart.
            model.lifetime[r.creator_id].add(people)
            if (free := unprompted.get(r.creator_id)) is not None:
                for name in ("direct", "direct_active", "chain", "chain_active"):
                    setattr(people, name, getattr(people, name) - getattr(free, name))
                    setattr(model.organic, name, getattr(model.organic, name) + getattr(free, name))
            (model.everyone if r.creator_id in recruited else model.organic).add(people)
            if r.creator_id in recruited and r.creator_id not in posted:
                model.unassigned.add(people)
        elif r.campaign_id in organic_ids:
            model.unprompted[r.campaign_id][r.creator_id] = people
        elif r.campaign_id in ids:
            row = model.lines[r.campaign_id].get(r.creator_id)
            if row is not None:
                row.add(people)

    model.lines = {cid: rows for cid, rows in model.lines.items() if cid in ids}
    for rows in model.lines.values():
        for cid, row in rows.items():
            for kind in KINDS:
                setattr(model.lifetime[cid], kind, getattr(model.lifetime[cid], kind) + getattr(row, kind))
    model.everyone.creators = len({cid for rows in model.lines.values()
                                   for cid, l in rows.items() if l.joined})
    for c in counted:
        t = model.total(c)
        for kind in KINDS:
            setattr(model.everyone, kind, getattr(model.everyone, kind) + getattr(t, kind))
    for kind in KINDS:
        setattr(model.everyone, kind, getattr(model.everyone, kind) + getattr(model.unassigned, kind))
    return model
