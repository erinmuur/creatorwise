"""Fully loaded CAC (costs.py, tools/refresh_cac.py, tools/load_devices.py).

Invented creators and example.com addresses.
"""

import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DATA = tempfile.mkdtemp()
os.environ.update(
    DASHBOARD_PASSWORD="test-password", SECRET_KEY="test-secret",
    INGEST_TOKEN="t", SEED_SAMPLE_DATA="0",
    DATABASE_URL="sqlite:///" + os.path.join(DATA, "creatorwise.db"),
)

import app as appmod  # noqa: E402
import costs  # noqa: E402
from models import (CampaignReferral, Campaign, Creator, CreatorEmail, Device, GiftedBooks,  # noqa: E402
                    Participation, Payment, Reach, UgcPiece, db)
from tools import load_devices, refresh_cac  # noqa: E402
from tools.refresh_all_referrals import RefusedFile  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.ctx = appmod.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        self.one = Campaign(name="One", slug="one", starts_on=date(2026, 1, 1), ends_on=date(2026, 2, 28))
        self.two = Campaign(name="Two", slug="two", starts_on=date(2026, 4, 1), ends_on=date(2026, 5, 31))
        self.three = Campaign(name="Three", slug="three", starts_on=date(2026, 7, 1), ends_on=date(2026, 8, 31))
        self.organic = Campaign(name="Organic Plugs", slug="organic-plugs", starts_on=date(2026, 1, 1))
        db.session.add_all([self.one, self.two, self.three, self.organic])
        db.session.flush()
        self.bea = self.creator("Bea Lune", {self.one: "content_delivered", self.two: "content_delivered"})
        self.pax = self.creator("Pax Quill", {self.two: "contacted"})
        costs.save({"hourly_rate": "60", "minutes:one": "60", "minutes:two": "15"})

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def creator(self, name, statuses):
        c = Creator(name=name, email=f"{name.split()[0].lower()}@example.com")
        db.session.add(c)
        db.session.flush()
        for campaign, status in statuses.items():
            db.session.add(Participation(creator_id=c.id, campaign_id=campaign.id, status=status))
        db.session.commit()
        return c

    def device(self, creator, sent_on, cents=20001):
        db.session.add(Device(creator_id=creator.id, sent_on=sent_on, cost_cents=cents))
        db.session.commit()

    def shares(self, creator, kind):
        m = costs.build()
        return [getattr(m.line(c, creator), kind) if m.line(c, creator) else 0 for c in m.campaigns]


class CostTests(Base):
    def test_a_device_splits_over_campaigns_joined_and_adds_up(self):
        self.device(self.bea, date(2025, 12, 1))
        self.assertEqual(self.shares(self.bea, "device"), [10001, 10000, 0])
        costs.save({"device_first_share": "70"})
        self.assertEqual(sum(self.shares(self.bea, "device")), 20001)
        self.assertEqual(self.shares(self.bea, "device")[0], 14001)

    def test_a_device_sent_later_costs_nothing_before_it(self):
        self.device(self.bea, date(2026, 3, 10))
        self.assertEqual(self.shares(self.bea, "device"), [0, 20001, 0])

    def test_a_device_sent_after_everything_stays_with_the_last(self):
        self.device(self.bea, date(2026, 9, 10))
        self.assertEqual(self.shares(self.bea, "device"), [0, 20001, 0])

    def test_spend_on_someone_who_never_joined_still_counts_overall(self):
        self.device(self.pax, date(2026, 1, 5))
        m = costs.build()
        self.assertIsNone(m.line(self.two, self.pax))
        self.assertEqual((m.unassigned.device, m.everyone.device), (20001, 20001))

    def test_the_stickers_beta_is_left_out_not_moved_on(self):
        self.one.slug = "bookwise-stickers-beta"
        self.device(self.bea, date(2025, 12, 1))
        db.session.add(GiftedBooks(creator_id=self.bea.id, window_to=date(2026, 2, 28), orders=1, cents=500))
        db.session.commit()
        m = costs.build()
        self.assertEqual([c.slug for c in m.campaigns], ["two", "three"])
        two = m.line(self.two, self.bea)
        self.assertEqual((two.device, two.books, two.time, two.is_new), (10000, 0, 1500, False))
        self.assertEqual((m.everyone.cost, m.unassigned.cost), (11500, 0))
        # Sent after it ended to someone who posted for nothing else: not dropped.
        solo = self.creator("Solo Reed", {self.one: "content_delivered"})
        self.device(solo, date(2026, 3, 10), 8000)
        self.assertEqual(costs.build().unassigned.device, 8000)

    def test_only_creators_who_posted_count_in_a_campaign(self):
        # Opted in to two campaigns, posted for the second alone.
        kit = self.creator("Kit Rowe", {self.one: "opted_in", self.two: "content_delivered"})
        idle = self.creator("Idle Marsh", {self.two: "opted_in"})
        self.device(kit, date(2025, 12, 1), 10000)
        self.device(idle, date(2025, 12, 1), 7000)
        db.session.add_all([
            Reach(creator_id=idle.id, campaign_id=None, direct=3, direct_active=1),
            Reach(creator_id=idle.id, campaign_id=self.two.id, direct=3, direct_active=1)])
        db.session.commit()
        m = costs.build()
        self.assertEqual(self.shares(kit, "device"), [0, 10000, 0])
        self.assertIsNone(m.line(self.one, kit))
        self.assertIsNone(m.line(self.two, idle))
        self.assertEqual(m.total(self.two).signups, 0)
        u = m.unassigned
        self.assertEqual((u.device, u.time, u.direct, u.creators), (7000, 6000 + 1500, 3, 2))
        self.assertEqual(m.everyone.signups, 3)
        # Lifetime figures see them anyway, and add up to the whole.
        life = m.lifetime[idle.id]
        self.assertEqual((life.device, life.time, life.signups, life.per_signup), (7000, 1500, 3, 2833))
        self.assertEqual(sum(t.cost for t in m.lifetime.values()), m.everyone.cost)
        self.assertEqual(sum(t.active for t in m.lifetime.values()), m.everyone.active)
        self.assertEqual(m.everyone.cost, u.cost + sum(m.total(c).cost for c in m.campaigns))

    def test_a_referral_belongs_to_the_latest_campaign_posted_for(self):
        def post(creator, campaign, *days):
            for day in days:
                db.session.add(UgcPiece(creator_id=creator.id, campaign_id=campaign.id, title="t", posted_on=day))
            db.session.commit()
        # Posted for the second campaign late: the first keeps them until then.
        post(self.bea, self.one, date(2026, 1, 20), None)
        post(self.bea, self.two, date(2026, 5, 9), date(2026, 4, 12))
        credits = costs.credits()
        self.assertEqual(credits[self.bea.id], [(None, self.one.id), (date(2026, 4, 12), self.two.id)])
        self.assertNotIn(self.pax.id, credits)                 # contacted, never posted
        # An undated post counts from the campaign's start.
        kit = self.creator("Kit Rowe", {self.two: "content_delivered", self.three: "content_delivered"})
        post(kit, self.three, None)
        self.assertEqual(costs.credits()[kit.id], [(None, self.two.id), (date(2026, 7, 1), self.three.id)])
        # Unprompted posts keep what they brought in; the recruit gets the rest.
        plug = self.creator("Wren Vale", {self.organic: "content_delivered", self.two: "content_delivered"})
        post(plug, self.organic, date(2026, 2, 1))
        self.assertEqual(costs.credits()[plug.id], [(None, self.organic.id), (date(2026, 4, 1), self.two.id)])
        solo = self.creator("Solo Reed", {self.one: "opted_in", self.organic: "content_delivered"})
        post(solo, self.organic, date(2026, 2, 3))
        self.assertEqual(costs.credits()[solo.id], [(date(2026, 2, 3), self.organic.id)])
        db.session.add_all([
            Reach(creator_id=plug.id, campaign_id=None, direct=50, chain=5),
            Reach(creator_id=plug.id, campaign_id=self.organic.id, direct=46, chain=5),
            Reach(creator_id=plug.id, campaign_id=self.two.id, direct=4)])
        db.session.commit()
        m = costs.build()
        self.assertEqual((m.total(self.two).signups, m.everyone.signups, m.organic.signups), (4, 4, 51))
        self.assertEqual(m.lifetime[plug.id].signups, 55)
        # An uncounted campaign is never credited.
        self.one.slug = "bookwise-stickers-beta"
        db.session.commit()
        self.assertEqual(costs.credits()[self.bea.id], [(None, self.two.id)])

    def test_split(self):
        self.assertEqual(costs.split(100, 1, 30), [100])
        self.assertEqual(costs.split(100, 3), [34, 33, 33])
        self.assertEqual(costs.split(100, 2, 70), [70, 30])
        self.assertEqual(sum(costs.split(101, 3, 33)), 101)

    def test_books_go_to_the_period_they_fell_in(self):
        for end, cents in ((date(2026, 2, 28), 500), (date(2026, 5, 31), 700)):
            db.session.add(GiftedBooks(creator_id=self.bea.id, window_to=end, orders=1, cents=cents))
        late = self.creator("Juno Hart", {self.two: "content_delivered"})
        db.session.add(GiftedBooks(creator_id=late.id, window_to=date(2026, 2, 28), orders=1, cents=900))
        db.session.commit()
        self.assertEqual(self.shares(self.bea, "books"), [500, 700, 0])
        self.assertEqual(self.shares(late, "books"), [0, 900, 0])      # before their first campaign

    def test_time_is_per_campaign_with_an_optional_rate_for_new_people(self):
        self.assertEqual(self.shares(self.bea, "time"), [6000, 1500, 0])
        costs.save({"onboarding_minutes": "90"})
        self.assertEqual(self.shares(self.bea, "time"), [9000, 1500, 0])

    def test_people_count_once_overall_and_organic_is_apart(self):
        plug = self.creator("Wren Vale", {self.organic: "content_delivered"})
        db.session.add_all([
            Payment(creator_id=self.bea.id, campaign_id=self.one.id, status="paid", base_cents=10000),
            Reach(creator_id=self.bea.id, campaign_id=None, direct=10, direct_active=4, chain=2, chain_active=1),
            Reach(creator_id=self.bea.id, campaign_id=self.one.id, direct=9, direct_active=4, chain=2, chain_active=1),
            Reach(creator_id=self.bea.id, campaign_id=self.two.id, direct=5, direct_active=2),
            Reach(creator_id=plug.id, campaign_id=None, direct=50, direct_active=50)])
        db.session.commit()
        m = costs.build()
        self.assertEqual((m.everyone.signups, m.everyone.active, m.organic.direct), (12, 5, 50))
        one = m.total(self.one)
        self.assertEqual((one.cost, one.per_signup, one.per_direct), (16000, 1455, 1778))
        self.assertIsNone(m.total(self.three).per_signup)

    def test_assumptions_are_checked(self):
        clean, errors = costs.check({"hourly_rate": "$70", "minutes:two": "", "target_cac": "lots", "x": "1"})
        self.assertEqual(clean, {"hourly_rate": "70", "minutes:two": ""})
        self.assertEqual(len(errors), 1)

    def test_a_newer_live_edit_is_kept(self):
        costs.save({"hourly_rate": "60"}, now=datetime(2026, 1, 1))
        conn = sqlite3.connect(os.path.join(DATA, "creatorwise.db"))
        rows = [{"key": "hourly_rate", "value": "80", "updated_at": "2099-01-01T00:00:00"},
                {"key": "minutes:one", "value": "5", "updated_at": "2000-01-01T00:00:00"}]
        self.assertEqual(costs.merge_assumptions(conn, rows), 1)
        conn.close()
        db.session.expire_all()
        self.assertEqual((costs.assumptions()["hourly_rate"], costs.assumptions()["minutes:one"]), ("80", "60"))


class LoaderTests(Base):
    def row(self, first, last, status="Order", cost="200.00"):
        return {"First name": first, "Last name": last, "Status": status, "Total cost": cost,
                "Sent": "2026-03-01", "Product": "Reader"}

    def test_devices_match_on_full_names_only(self):
        out = load_devices.plan([self.row("Bea", "Lune"), self.row("Bea", "Moon"), self.row("Quill", "P"),
                                 self.row("Pax", "Quill", "Cancelled"), self.row("Pax", "Quill", "Returned"),
                                 self.row("Staff", "Member")], {"Quill P": self.pax.id, "Staff Member": None})
        self.assertEqual([(i["creator"].id, i["cents"]) for i in out["load"]],
                         [(self.bea.id, 20000), (self.pax.id, 20000), (self.pax.id, 0)])
        self.assertEqual([i["name"] for i in out["held"]], ["Bea Moon"])
        self.assertEqual((len(out["not_creators"]), out["cancelled"]), (1, 1))

    def test_shared_addresses_are_left_out(self):
        for c in (self.bea, self.pax):
            db.session.add(CreatorEmail(creator_id=c.id, address="both@example.com"))
        db.session.commit()
        self.assertEqual([a for _i, a in refresh_cac.own_addresses()], ["bea@example.com", "pax@example.com"])
        sql = refresh_cac.reach_sql()
        self.assertIn(f"c{self.two.id}_credited", sql)
        self.assertIn(f"({self.bea.id},{self.two.id},DATE '2026-04-01')", sql)
        self.assertNotIn("both@example.com", sql)

    def test_results_must_add_up(self):
        good = {"columns": ["cid", "accounts", "all_time"],
                "rows": [[-1, "1:7,2:9=2/16", None], [0, None, "3/1/1/0"], [1, None, "2/1/0/0"], [2, None, "1/0/1/0"]]}
        cells, text = refresh_cac.parse(good, 4)
        self.assertEqual(refresh_cac.parse_accounts(text), [(1, 7), (2, 9)])
        self.assertEqual(cells["all_time"][1], (2, 1, 0, 0))
        good["rows"][2][2] = "3/1/0/0"
        with self.assertRaises(RefusedFile):
            refresh_cac.parse(good, 4)
        with self.assertRaises(RefusedFile):
            refresh_cac.parse_accounts("1:7,2:8=2/16")

    def test_books_load_by_period(self):
        refresh_cac.load_books({"b_20260228": {self.bea.id: (2, 900)}, "b_20260531": {self.bea.id: (0, 0)}},
                               date(2026, 6, 1))
        rows = GiftedBooks.query.all()
        self.assertEqual([(r.window_to, r.orders, r.cents) for r in rows], [(date(2026, 2, 28), 2, 900)])


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client = appmod.app.test_client()
        self.client.post("/login", data={"password": "test-password"})

    def test_referrals_show_direct_and_all_in_and_count_nobody_twice(self):
        # Wren posted unprompted, then was recruited: the by-date counts of the
        # two campaigns overlap (9 of the 46 are in both).
        wren = self.creator("Wren Vale", {self.organic: "content_delivered", self.two: "content_delivered"})
        ada = self.creator("Ada Penn", {self.two: "opted_in"})          # never posted
        for campaign, n in ((self.organic, 46), (self.two, 9)):
            db.session.add(CampaignReferral(creator_id=wren.id, campaign_id=campaign.id, referrals=n))
        db.session.add_all([
            CampaignReferral(creator_id=ada.id, campaign_id=self.two.id, referrals=7),
            UgcPiece(creator_id=wren.id, campaign_id=self.two.id, title="t", posted_on=date(2026, 4, 12)),
            CampaignReferral(creator_id=self.bea.id, campaign_id=self.three.id, referrals=0)])
        db.session.commit()
        # Before anything is measured: the by-date count, with no all-in.
        self.assertEqual(costs.build().creator_refs(wren), costs.Refs(55))
        for creator, campaign, direct, chain in (
                (wren, None, 46, 6), (wren, self.organic, 41, 6), (wren, self.two, 5, 0),
                (self.bea, None, 30, 3), (self.bea, self.one, 20, 3), (self.bea, self.two, 10, 0),
                (ada, None, 7, 1)):
            db.session.add(Reach(creator_id=creator.id, campaign_id=campaign and campaign.id, direct=direct,
                                 chain=chain, measured_at=datetime(2026, 5, 1)))
        db.session.commit()
        m = costs.build()
        show = lambda refs: (refs.direct, refs.all_in)
        self.assertEqual(show(m.creator_refs(wren)), (46, 52))
        self.assertEqual([show(m.campaign_refs(c)) for c in (self.one, self.two, self.organic)],
                         [(20, 23), (15, 15), (41, 47)])
        # Campaigns plus the creator who never posted: everyone, once.
        everyone = [m.creator_refs(c) for c in Creator.query.all()]
        self.assertEqual((sum(r.direct for r in everyone), sum(r.all_in for r in everyone)), (83, 93))
        self.assertEqual((20 + 15 + 41 + 7, 23 + 15 + 47 + 8), (83, 93))
        # Never posted: the by-date count, and said not to be in the total.
        kept = m.in_campaign(self.two, [ada], 7)
        self.assertEqual(show(kept), (7, None))
        self.assertIn("Not in its total", kept.note)
        # Posted elsewhere: they count there, not here too.
        self.assertIsNone(m.in_campaign(self.three, [self.bea], 4).direct)
        page = lambda url: " ".join(re.sub(r"<[^>]+>", " ", self.client.get(url).get_data(as_text=True)).split())
        self.assertIn("Direct referrals 46 used their code, all time All-in referrals 52", page(f"/creators/{wren.id}"))
        self.assertIn("Direct referrals 15 to date", page("/campaigns/two"))
        self.assertIn("5 direct · 5 all-in", page("/campaigns/two"))
        self.assertIn("All-in referrals 47", page("/campaigns/organic-plugs"))
        self.assertIn("Direct referrals 83", page("/"))

    def test_pages_render_and_the_form_saves(self):
        self.device(self.bea, date(2025, 12, 1))
        db.session.add(Reach(creator_id=self.bea.id, campaign_id=self.one.id, direct=4, direct_active=2))
        db.session.commit()
        for url in ("/cac", "/campaigns/one?sort=loaded", f"/campaigns/one/creators/{self.bea.id}",
                    "/campaigns/organic-plugs", "/creators?sort=cac", f"/creators/{self.bea.id}",
                    f"/creators/{self.pax.id}"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertIn(b"Fully loaded", self.client.get("/campaigns/one").data)
        self.assertNotIn(b"Fully loaded", self.client.get("/campaigns/organic-plugs").data)
        self.assertIn(b"Lifetime CAC", self.client.get(f"/creators/{self.bea.id}").data)
        self.assertNotIn(b"Lifetime CAC", self.client.get(f"/creators/{self.pax.id}").data)
        self.assertEqual(self.client.post("/cac", data={"hourly_rate": "1"}).status_code, 400)
        with self.client.session_transaction() as session:
            token = next(v for k, v in session.items() if "csrf" in k)
        self.client.post("/cac", data={"hourly_rate": "99", "csrf_token": token})
        db.session.expire_all()
        self.assertEqual(costs.assumptions()["hourly_rate"], "99")
        bad = self.client.post("/cac", data={"hourly_rate": "abc", "csrf_token": token})
        self.assertEqual((bad.status_code, costs.assumptions()["hourly_rate"]), (400, "99"))


if __name__ == "__main__":
    unittest.main()
