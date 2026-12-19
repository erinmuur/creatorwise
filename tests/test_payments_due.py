"""Payments owed (payments.refresh, tools/payments_due.py, the Payments page).

Invented creators, example.com addresses, made-up bank numbers.
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DATA = tempfile.mkdtemp()
os.environ.update(
    DASHBOARD_PASSWORD="test-password", SECRET_KEY="test-secret",
    INGEST_TOKEN="t", SEED_SAMPLE_DATA="0",
    DATABASE_URL="sqlite:///" + os.path.join(DATA, "creatorwise.db"),
)

import app as appmod  # noqa: E402
import costs  # noqa: E402
import payments  # noqa: E402
from models import (Campaign, Creator, Participation, Payment, PaymentDetails,  # noqa: E402
                    PlatformPost, UgcPiece, db)
from tools import payments_due as pd  # noqa: E402

TODAY = date(2026, 11, 20)


class Base(unittest.TestCase):
    def setUp(self):
        self.ctx = appmod.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        self.camp = Campaign(name="Readwise Books Announcement", slug="books-announcement")
        db.session.add(self.camp)
        db.session.flush()
        self.bea = self.creator("Bea Lune", [date(2026, 11, 1), date(2026, 11, 5)])
        self.pax = self.creator("Pax Quill (Quill Reads)", [date(2026, 11, 12)])
        self.juno = self.creator("Juno Hart", [None, date(2026, 11, 2)])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def creator(self, name, dates):
        c = Creator(name=name, email=f"{name.split()[0].lower()}@example.com")
        db.session.add(c)
        db.session.flush()
        db.session.add(Participation(creator_id=c.id, campaign_id=self.camp.id,
                                     status="content_delivered"))
        for d in dates:
            piece = UgcPiece(creator_id=c.id, campaign_id=self.camp.id, posted_on=d)
            db.session.add(piece)
        db.session.flush()
        return c

    def pay(self, creator):
        return Payment.query.filter_by(creator_id=creator.id).one()


class RefreshTests(Base):
    def test_due_fourteen_days_after_the_first_post(self):
        payments.refresh(self.camp, TODAY)
        bea = self.pay(self.bea)
        self.assertEqual((bea.first_posted_on, bea.due_on, bea.status),
                         (date(2026, 11, 1), date(2026, 11, 15), "pending"))
        self.assertEqual((bea.referral_from, bea.referral_to), (date(2026, 11, 1), date(2026, 11, 14)))
        self.assertEqual(self.pay(self.pax).status, "upcoming")         # due Nov 26

    def test_an_undated_piece_holds_the_date_back(self):
        _, _, undated = payments.refresh(self.camp, TODAY)
        self.assertEqual(undated, ["Juno Hart"])
        self.assertIsNone(self.pay(self.juno).due_on)

    def test_paid_is_never_touched(self):
        payments.refresh(self.camp, TODAY)
        payments.mark_paid(self.pay(self.bea), date(2026, 11, 16))
        db.session.commit()
        payments.refresh(self.camp, date(2026, 12, 1))
        self.assertEqual(self.pay(self.bea).status, "paid")

    def test_amount_is_base_plus_bonus(self):
        payments.refresh(self.camp, TODAY)
        bea = self.pay(self.bea)
        self.assertFalse(bea.amount_known)
        bea.referrals = 12
        self.assertEqual((bea.total_cents, payments.money(bea.total_cents)), (16000, "$160"))


class CacTests(Base):
    def test_cost_per_campaign_referral(self):
        from models import CampaignReferral
        payments.refresh(self.camp, TODAY)
        bea = self.pay(self.bea)
        bea.referrals = 4                                   # bonus window: $100 + 4 x $5
        db.session.add(CampaignReferral(campaign_id=self.camp.id, creator_id=self.bea.id,
                                        referrals=40))
        db.session.commit()
        cac = self.camp.cac_for(self.bea, costs.build())                   # $120 paid for 4 bonus referrals,
        self.assertEqual((cac["state"], cac["cents"], cac["paid_cents"], cac["referrals"]),
                         ("ok", 300, 12000, 40))            # / all 40 in the campaign

    def test_cac_divides_by_all_in_referrals_but_pay_does_not(self):
        from models import CampaignReferral, Reach
        payments.refresh(self.camp, TODAY)
        self.pay(self.bea).referrals = 4                    # $120: 4 direct in the 14 days
        self.pay(self.juno).referrals = 0                   # $100
        db.session.add(CampaignReferral(campaign_id=self.camp.id, creator_id=self.bea.id, referrals=40))
        for c, direct, chain in ((self.bea, 30, 10), (self.juno, 0, 0), (self.pax, 5, 5)):
            for where in (self.camp.id, None):
                db.session.add(Reach(creator_id=c.id, campaign_id=where, direct=direct, chain=chain,
                                     measured_at=datetime(2026, 11, 20)))
        db.session.commit()
        model = costs.build()
        cac = self.camp.cac_for(self.bea, model)            # credited 30 + 10, not the by-date 40
        self.assertEqual((cac["cents"], cac["direct"], cac["referrals"]), (300, 30, 40))
        self.assertEqual(self.pay(self.bea).total_cents, 12000)
        blended = self.camp.blended_cac(model)              # Pax's fee isn't known: left out
        self.assertEqual((blended["cents"], blended["direct"], blended["referrals"], blended["counted"]),
                         (550, 30, 40, 2))
        # Only an invitee's invitee: still a referral to divide by.
        reach = Reach.query.filter_by(creator_id=self.bea.id, campaign_id=self.camp.id).one()
        reach.direct, reach.chain = 1, 59
        db.session.commit()
        self.assertEqual(self.camp.cac_for(self.bea, costs.build())["cents"], 200)

    def test_paid_rows_get_a_window_but_keep_their_status(self):
        payments.refresh(self.camp, TODAY)
        bea = self.pay(self.bea)
        payments.mark_paid(bea, date(2026, 11, 16))
        bea.first_posted_on = bea.referral_from = bea.referral_to = bea.due_on = None
        db.session.commit()
        payments.refresh(self.camp, TODAY)
        self.assertEqual((bea.status, bea.referral_from), ("paid", date(2026, 11, 1)))
        self.assertIn(bea, pd.to_count([bea], TODAY))       # its bonus can be counted

    def test_no_referrals_and_uncounted_say_so(self):
        payments.refresh(self.camp, TODAY)
        self.assertEqual(self.camp.cac_for(self.pax, costs.build())["state"], "pending")   # bonus not counted
        self.pay(self.bea).referrals = 0
        self.assertEqual(self.camp.cac_for(self.bea, costs.build())["state"], "no_referrals")
        other = Campaign(name="Unpaid", slug="unpaid")
        self.assertIsNone(other.cac_for(self.bea, costs.build()))

    def test_blended_cac_covers_counted_creators_only(self):
        from models import CampaignReferral
        payments.refresh(self.camp, TODAY)
        self.pay(self.bea).referrals = 4                    # $120, 40 campaign referrals
        self.pay(self.juno).referrals = 0                   # $100, no referrals: still a cost
        db.session.add(CampaignReferral(campaign_id=self.camp.id, creator_id=self.bea.id,
                                        referrals=40))
        db.session.add(CampaignReferral(campaign_id=self.camp.id, creator_id=self.pax.id,
                                        referrals=10))      # bonus not counted: left out
        db.session.commit()
        b = self.camp.blended_cac(costs.build())
        self.assertEqual((b["paid_cents"], b["referrals"], b["cents"], b["counted"]),
                         (22000, 40, 550, 2))

    def test_a_campaign_paid_from_invoices(self):
        from models import CampaignReferral
        soft = Campaign(name="Bookwise Softlaunch", slug="bookwise-softlaunch")
        db.session.add(soft)
        db.session.flush()
        self.assertFalse(soft.pays_creators)                # nothing on file: no CAC at all
        for c in (self.bea, self.pax):
            db.session.add(Participation(creator_id=c.id, campaign_id=soft.id,
                                         status="content_delivered"))
            db.session.add(UgcPiece(creator_id=c.id, campaign_id=soft.id))
        db.session.add(Payment(creator_id=self.bea.id, campaign_id=soft.id, status="paid",
                               base_cents=24100, per_referral_cents=0, referrals=0))
        db.session.add(CampaignReferral(campaign_id=soft.id, creator_id=self.bea.id, referrals=10))
        db.session.commit()
        self.assertTrue(soft.pays_creators and not soft.has_pay_rules)
        self.assertEqual(soft.cac_for(self.bea, costs.build())["cents"], 2410)          # $241 / 10
        self.assertEqual(soft.cac_for(self.pax, costs.build())["state"], "no_invoice")
        self.assertEqual(soft.blended_cac(costs.build())["counted"], 1)
        payments.refresh(self.camp, TODAY)                                # leaves it alone
        self.assertEqual(Payment.query.filter_by(campaign_id=soft.id).count(), 1)

    def test_a_creator_not_paid_counts_at_zero(self):
        from models import CampaignReferral
        soft = Campaign(name="Bookwise Softlaunch", slug="bookwise-softlaunch")
        db.session.add(soft)
        db.session.flush()
        for c in (self.bea, self.pax):
            db.session.add(Participation(creator_id=c.id, campaign_id=soft.id,
                                         status="content_delivered"))
            db.session.add(UgcPiece(creator_id=c.id, campaign_id=soft.id))
        db.session.add(Payment(creator_id=self.bea.id, campaign_id=soft.id, status="paid",
                               base_cents=10000, per_referral_cents=0, referrals=0))
        db.session.add(Payment(creator_id=self.pax.id, campaign_id=soft.id, status="not_paid",
                               base_cents=0, per_referral_cents=0, referrals=0,
                               note="never sent payment details"))
        db.session.add(CampaignReferral(campaign_id=soft.id, creator_id=self.bea.id, referrals=8))
        db.session.add(CampaignReferral(campaign_id=soft.id, creator_id=self.pax.id, referrals=2))
        db.session.commit()
        cac = soft.cac_for(self.pax, costs.build())
        self.assertEqual((cac["state"], cac["paid_cents"], cac["referrals"]), ("not_paid", 0, 2))
        blended = soft.blended_cac(costs.build())                         # $100 / (8 + 2)
        self.assertEqual((blended["cents"], blended["counted"]), (1000, 2))

    def test_a_window_widened_by_hand_survives_refresh(self):
        payments.refresh(self.camp, TODAY)
        row = self.pay(self.bea)
        start = row.referral_from
        row.referral_from, row.referrals = start - timedelta(days=10), 9
        db.session.commit()
        payments.refresh(self.camp, TODAY)
        row = self.pay(self.bea)
        self.assertEqual((row.referral_from, row.referrals), (start - timedelta(days=10), 9))

    def test_a_window_moved_to_a_later_post_survives_refresh(self):
        payments.refresh(self.camp, TODAY)
        row = self.pay(self.bea)
        first = row.first_posted_on
        later = first + timedelta(days=18)
        row.referral_from, row.referral_to, row.referrals = later, later + timedelta(days=13), None
        db.session.commit()
        payments.refresh(self.camp, TODAY)
        row = self.pay(self.bea)
        self.assertEqual((row.first_posted_on, row.referral_from), (first, later))
        self.assertEqual(row.referral_to, later + timedelta(days=13))
        self.assertEqual(row.due_on, later + timedelta(days=14))   # after the moved window
        self.assertIsNone(row.referrals)

    def test_refresh_leaves_a_not_paid_row_alone(self):
        db.session.add(Payment(creator_id=self.bea.id, campaign_id=self.camp.id,
                               status="not_paid", base_cents=0, referrals=0))
        db.session.commit()
        payments.refresh(self.camp, TODAY)
        self.assertEqual(self.pay(self.bea).status, "not_paid")


class ReferralTests(Base):
    def test_the_checksum_is_enforced(self):
        good = {"rows": [[None, 5], [1, 3], [3, 2]]}
        self.assertEqual(pd.check_result(good, {1, 3, 7}), {1: 3, 3: 2, 7: 0})
        with self.assertRaises(ValueError):
            pd.check_result({"rows": [[None, 6], [1, 3], [3, 2]]}, {1, 3})
        with self.assertRaises(ValueError):
            pd.check_result({"rows": [[None, 3], [99, 3]]}, {1})

    def test_the_query_covers_each_creators_own_window(self):
        payments.refresh(self.camp, TODAY)
        holders = {"bea@example.com": {self.bea.id}}
        sql, asked = pd.referral_sql(pd.to_count(Payment.query.all(), TODAY), holders)
        self.assertEqual(asked, [self.bea.id])
        self.assertIn("DATE '2026-11-01', DATE '2026-11-15'", sql)
        self.assertIn("GROUP BY ROLLUP", sql)


class EmailTests(Base):
    def setUp(self):
        super().setUp()
        payments.refresh(self.camp, TODAY)
        self.pay(self.bea).referrals = 2
        db.session.add(PaymentDetails(creator_id=self.bea.id, payee_name="Bea Lune",
                                      bank_name="Example Bank", account_number="000123456789",
                                      routing_number="021000021"))
        self.bea.payment_method = "bank"
        db.session.commit()

    def test_invoice_spec(self):
        spec = pd.invoice_spec(self.pay(self.bea), 1001, TODAY)
        self.assertEqual(spec["lines"][0], {
            "description": "Readwise Books Announcement Post — November 1, 2026", "amount": "$100"})
        self.assertEqual(spec["lines"][1]["description"], "Referral Bonus ($5 x 2)")
        self.assertEqual(spec["total"], "$110")
        self.assertIn("Routing #: 021000021", spec["payTo"])

    def test_an_international_invoice_names_the_swift_code(self):
        d = self.bea.payment_details
        d.account_number, d.routing_number, d.swift_code = \
            "GB82WEST12345698765432", None, "DEUTDEFF500"
        self.bea.payment_method = "intl_ach"
        db.session.commit()
        self.assertTrue(self.bea.payment_ready)
        pay_to = pd.invoice_spec(self.pay(self.bea), 1001, TODAY)["payTo"]
        self.assertIn("SWIFT: DEUTDEFF500", pay_to)
        self.assertFalse(any(line.startswith("Routing") for line in pay_to))

    def test_the_right_template_and_first_name(self):
        self.assertEqual(pd.first_name(self.pax), "Pax")
        juno_pay = self.pay(self.juno)
        self.assertFalse(pd.ready_for_email(juno_pay))        # no date yet
        self.assertTrue(self.bea.payment_ready)
        body = pd.html(pd.DETAILS_ON_FILE.format(first_name="Bea"))
        self.assertIn("confirm the attached payment details", body)
        self.assertTrue(body.startswith("<p>Hey Bea"))


class FollowUpTests(Base):
    def test_details_arriving_later_bring_the_invoice_email(self):
        payments.refresh(self.camp, TODAY)
        bea = self.pay(self.bea)
        bea.referrals = 0
        db.session.commit()
        self.assertTrue(pd.ready_for_email(bea))               # never emailed
        bea.drafted_on, bea.draft_id = TODAY, "details:d1"
        db.session.commit()
        self.assertFalse(pd.ready_for_email(bea))              # asked; nothing back yet
        self.assertEqual([p.id for p in pd.awaiting(Payment.query.all())], [bea.id])
        db.session.add(PaymentDetails(creator_id=self.bea.id, account_number="000123456789",
                                      routing_number="021000021"))
        db.session.commit()
        db.session.refresh(self.bea)
        self.assertTrue(pd.ready_for_email(bea))               # details in: invoice email
        self.assertEqual(pd.awaiting(Payment.query.all()), [])
        bea.draft_id = "invoice:d2"
        self.assertFalse(pd.ready_for_email(bea))              # and only once


class PageTests(Base):
    def setUp(self):
        super().setUp()
        payments.refresh(self.camp, TODAY)
        self.client = appmod.app.test_client()
        self.client.post("/login", data={"password": "test-password"})

    def test_campaign_page_filters_and_sorts_by_cac(self):
        from models import CampaignReferral
        self.pay(self.bea).referrals = 20                   # $200 / 40 campaign = $5
        self.pay(self.juno).referrals = 2                   # $110 / 2 campaign = $55
        for c, n in ((self.bea, 40), (self.juno, 2)):
            db.session.add(CampaignReferral(campaign_id=self.camp.id, creator_id=c.id,
                                            referrals=n))
        db.session.commit()                                 # Pax: bonus not counted yet
        url = "/campaigns/books-announcement"

        def names(query):
            page = self.client.get(url + query).get_data(as_text=True)
            return [n for n in ("Bea Lune", "Juno Hart", "Pax Quill")
                    if f"<span>{n}" in page], page

        shown, page = names("")
        self.assertIn("$5–$10 · 1", page)                  # $5 is the band's floor
        self.assertIn("Over $50 · 1", page)
        self.assertIn("No CAC yet · 1", page)
        self.assertNotIn("Under $5", page)                  # empty bands aren't offered
        self.assertNotIn("$10–$25", page)
        self.assertEqual([appmod.cac_band({"state": "ok", "cents": c}) for c in (499, 500, 999, 1000)],
                         ["under-5", "5-10", "5-10", "10-25"])
        self.assertEqual(names("?cac=5-10")[0], ["Bea Lune"])
        self.assertEqual(names("?cac=none")[0], ["Pax Quill"])
        self.assertEqual(len(names("?cac=bogus")[0]), 3)    # unknown filter: everyone

        def order(query):
            page = self.client.get(url + query).get_data(as_text=True)
            return sorted(("Bea Lune", "Juno Hart", "Pax Quill"),
                          key=lambda n: page.index(f"<span>{n}"))

        self.assertEqual(order("?sort=cac"), ["Bea Lune", "Juno Hart", "Pax Quill"])
        self.assertEqual(order("?sort=cac&dir=desc"), ["Juno Hart", "Bea Lune", "Pax Quill"])

    def test_mark_paid_needs_the_token(self):
        pid = self.pay(self.bea).id
        page = self.client.get("/payments").get_data(as_text=True)
        self.assertIn("Bea Lune", page)
        self.assertEqual(self.client.post(f"/payments/{pid}/status",
                                          data={"status": "paid"}).status_code, 400)
        import re
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        self.client.post(f"/payments/{pid}/status", data={"status": "paid", "csrf_token": token})
        self.assertEqual(db.session.get(Payment, pid).status, "paid")


class MergeTests(unittest.TestCase):
    def test_a_newer_status_from_the_server_is_kept(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE payments (creator_id, campaign_id, status, paid_on, updated_at)")
        conn.execute("INSERT INTO payments VALUES (1, 6, 'pending', NULL, '2026-11-20 08:00:00.000000')")
        rows = [{"creator_id": 1, "campaign_id": 6, "status": "paid", "paid_on": "2026-11-20",
                 "updated_at": "2026-11-20T09:00:00"}]
        self.assertEqual(payments.merge_payments(conn, rows), 1)
        self.assertEqual(conn.execute("SELECT status, paid_on FROM payments").fetchone(),
                         ("paid", "2026-11-20"))
        rows[0].update(status="pending", updated_at="2026-11-20T07:00:00")   # older: ignored
        self.assertEqual(payments.merge_payments(conn, rows), 0)


if __name__ == "__main__":
    unittest.main()
