import hmac
import os
import secrets
from datetime import date

from dotenv import load_dotenv
load_dotenv()

from flask import (
    Flask, abort, g, jsonify, redirect, render_template, request, send_file,
    session, url_for,
)

from models import (
    FOLLOW_UP_ORDER,
    sum_known,
    Payment,
    PLATFORMS,
    PLATFORM_LABELS,
    REFERRAL_WINDOW_DAYS,
    Campaign,
    Creator,
    InboxItem,
    Participation,
    UgcPiece,
    db,
)
import inbox as inbox_lib
import auth
import costs
import avatars
import datasync
import media
import payments
import gmail
import scan as scan_lib

app = Flask(__name__)

# Resolve the SQLite path. In production Contextone mounts ./data at /app/data,
# so DATABASE_URL points inside it; locally we fall back to ./data/creatorwise.db.
_db_url = os.environ.get("DATABASE_URL", "")
if not _db_url:
    _data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    os.makedirs(_data_dir, exist_ok=True)
    _db_url = "sqlite:///" + os.path.join(_data_dir, "creatorwise.db")
elif _db_url.startswith("sqlite:////"):
    os.makedirs(os.path.dirname(_db_url.replace("sqlite:////", "/")), exist_ok=True)

app.config["SQLALCHEMY_DATABASE_URI"] = _db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Session hardening + the password gate. Everything except /healthz, /login and
# the token-authed /api/ingest requires a session from here on.
auth.configure(app)
auth.login_view(app)
auth.install(app)

# Token-authed upload of data/ from the machine that holds it (datasync.py).
app.register_blueprint(datasync.bp)

db.init_app(app)
with app.app_context():
    db.create_all()
    _raw = db.engine.raw_connection()
    try:
        payments.ensure_columns(_raw.driver_connection)
    finally:
        _raw.close()

    # Sample data for the deployed demo. Opt-in only, and only into an empty
    # database — it will never overwrite real data. Turn this off (and wipe the
    # volume) as soon as the real Betawise/Notion import lands.
    if os.environ.get("SEED_SAMPLE_DATA") == "1" and not Creator.query.first():
        import seed as _seed

        _seed.seed()
        app.logger.warning("seeded sample data (SEED_SAMPLE_DATA=1)")

# Start the Gmail inbox scanner. No-op unless GMAIL_CLIENT_ID / _SECRET /
# _REFRESH_TOKEN are all set, and only one gunicorn worker wins the timer.
scan_lib.start(app)


# --- formatting helpers -------------------------------------------------------

@app.template_filter("compact")
def compact(n):
    """1234 -> 1.2k, 1234567 -> 1.2m. Keeps table columns narrow."""
    if n is None:
        return "—"
    n = int(n)
    if abs(n) < 1000:
        return str(n)
    if abs(n) < 1_000_000:
        v = n / 1000
        return f"{v:.1f}k".replace(".0k", "k")
    v = n / 1_000_000
    return f"{v:.1f}m".replace(".0m", "m")


@app.template_filter("thousands")
def thousands(n):
    return "—" if n is None else f"{int(n):,}"


@app.template_filter("shortdate")
def shortdate(d):
    if not d:
        return "—"
    return d.strftime("%b %-d, %Y") if os.name != "nt" else d.strftime("%b %d, %Y")


def _costs():
    """The cost model — once per request. It holds every page's referral
    counts, so they agree and nobody is counted twice."""
    if "cost_model" not in g:
        g.cost_model = costs.build()
    return g.cost_model


def _piece_refs(piece):
    """Its makers' count for the campaign: a video has none of its own."""
    return _costs().in_campaign(piece.campaign, piece.creators, piece.creator_referrals)


@app.context_processor
def inject_globals():
    return {
        "campaign_refs": lambda c: _costs().campaign_refs(c),
        "creator_refs": lambda c: _costs().creator_refs(c),
        "participation_refs": lambda p: _costs().in_campaign(p.campaign, [p.creator], p.referrals),
        "piece_refs": _piece_refs,
        "nav_campaigns": Campaign.query.order_by(Campaign.starts_on.desc()).all(),
        "platform_labels": PLATFORM_LABELS,
        "platforms": PLATFORMS,
        "referral_window": REFERRAL_WINDOW_DAYS,
        "today": date.today(),
        "inbox_pending": InboxItem.query.filter_by(status="pending").count(),
        "payments_pending": Payment.query.filter_by(status="pending").count(),
        "avatar_ids": _avatar_ids(),
        "media_ids": _media_ids(),
        "media_thumb": _media_thumb,
        "csrf_token": _csrf_token,
    }


def _csrf_token():
    """A per-session token for forms that change sensitive data. SameSite=Lax
    already stops most cross-site posts; this closes the rest for the
    payment form, which carries bank details."""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def _csrf_ok():
    sent = request.form.get("csrf_token") or ""
    return bool(session.get("csrf")) and hmac.compare_digest(sent, session["csrf"])


def _media_folder():
    # MEDIA_DIR, like AVATAR_DIR, lets tests use a scratch folder.
    return app.config.get("MEDIA_DIR") or media.directory(
        app.config["SQLALCHEMY_DATABASE_URI"]
    )


def _media_ids():
    """Which pieces have a saved video or slides — once per request."""
    if "media_ids" not in g:
        g.media_ids = media.ids(_media_folder())
    return g.media_ids


def _media_thumb(piece_id):
    return media.thumbnail(_media_folder(), piece_id)


@app.route("/ugc/<int:piece_id>/media/<name>")
def ugc_media(piece_id, name):
    """A piece's saved video, poster, slide or transcript.

    Only names the piece actually has are served, so this cannot be walked
    into the rest of the data directory. Behind the session gate: these are
    creators' own videos and the dashboard is not public. `conditional`
    answers range requests, which is what lets a video seek.
    """
    path = media.servable(_media_folder(), piece_id, name)
    if path is None:
        abort(404)
    download = request.args.get("download") == "1"
    return send_file(
        path, conditional=True, max_age=3600, as_attachment=download,
        download_name=f"piece-{piece_id}-{name}" if download else None,
    )


def _avatar_folder():
    # AVATAR_DIR exists so tests can point at a scratch folder: with an
    # in-memory database there is no data directory to sit beside, and the
    # fallback would be the real one.
    return app.config.get("AVATAR_DIR") or avatars.directory(
        app.config["SQLALCHEMY_DATABASE_URI"]
    )


def _avatar_ids():
    """Who has a photo — one directory listing per request, not one per row."""
    if "avatar_ids" not in g:
        g.avatar_ids = avatars.ids(_avatar_folder())
    return g.avatar_ids


@app.route("/creators/<int:creator_id>/avatar")
def creator_avatar(creator_id):
    """A creator's profile photo. Behind the session gate like everything else:
    these are real people's faces and the dashboard is not public."""
    path = avatars.find(_avatar_folder(), creator_id)
    if path is None:
        abort(404)
    return send_file(path, max_age=3600)


# --- routes -------------------------------------------------------------------

@app.route("/")
def index():
    campaigns = Campaign.query.order_by(Campaign.starts_on.desc()).all()
    pieces = UgcPiece.query.all()

    # Ranked on the creator's campaign figure, since a video has none of its
    # own. One video per creator per campaign, so somebody with four videos
    # doesn't fill the list four times with the same number.
    seen, top_pieces = set(), []
    for piece in sorted(
        (p for p in pieces if _piece_refs(p).direct),
        key=lambda p: (-_piece_refs(p).direct, p.posted_on or date.max),
    ):
        key = (piece.campaign_id, frozenset(c.id for c in piece.creators))
        if key not in seen:
            seen.add(key)
            top_pieces.append(piece)
        if len(top_pieces) == 5:
            break
    creators = Creator.query.all()
    top_creators = sorted(creators, key=lambda c: _costs().creator_refs(c).direct, reverse=True)[:5]

    # The site-wide figure is everyone any creator ever brought in, each
    # person once. Until that has been measured it falls back to the sum of
    # the campaigns' by-date counts — never of the pieces, which would lose
    # every creator who earned referrals without posting.
    model = _costs()
    everyone = [model.creator_refs(c) for c in creators]
    windows = {c.referral_window for c in campaigns if c.referral_window}
    totals = {
        "creators": len(creators),
        "pieces": len(pieces),
        "referrals": costs.Refs(sum(r.direct for r in everyone), sum(r.all_in for r in everyone))
                     if model.measured_at else costs.Refs(sum(c.total_referrals for c in campaigns)),
        "referral_note": "all time, each person once" if model.measured_at else (
            campaigns[0].referral_window_label
            if len(windows) == 1
            else f"across {len(windows)} campaign windows" if windows else None
        ),
        "engagement": sum_known(p.engagement for p in pieces),
        "views": sum_known(p.views for p in pieces),
    }
    return render_template(
        "index.html",
        campaigns=campaigns,
        totals=totals,
        top_pieces=top_pieces,
        top_creators=top_creators,
    )


@app.route("/campaigns")
def campaigns():
    items = Campaign.query.order_by(Campaign.starts_on.desc()).all()
    return render_template("campaigns.html", campaigns=items)


# The campaign page is one card per creator: referrals are earned by a person
# in a campaign, not by a video, so that is the unit worth ranking.
CREATOR_SORTS = {
    "referrals": ("Referrals", lambda g: (
        -1 if g.referrals is None else g.referrals, g.creator.name.lower())),
    "pieces": ("Pieces", lambda g: (len(g.pieces), g.creator.name.lower())),
    "posted": ("Latest post", lambda g: (g.latest or date.min, g.creator.name.lower())),
    "name": ("Name", lambda g: g.creator.name.lower()),
}

# CAC bands for the campaign page's filter, in cents: (key, label, low, high),
# low inclusive, high exclusive. "none" is everyone without a cost per
# referral to state — bonus not counted yet, no referrals, not paid, no
# invoice — so the bands plus "none" always cover every card.
CAC_BANDS = [
    ("under-5", "Under $5", 0, 500),
    ("5-10", "$5–$10", 500, 1000),
    ("10-25", "$10–$25", 1000, 2500),
    ("25-50", "$25–$50", 2500, 5000),
    ("over-50", "Over $50", 5000, None),
    ("none", "No CAC yet", None, None),
]


def cac_band(cac):
    """The CAC_BANDS key one creator's cac_for() result falls in."""
    if not cac or cac["state"] != "ok":
        return "none"
    for key, _, low, high in CAC_BANDS:
        if low is not None and cac["cents"] >= low and (high is None or cac["cents"] < high):
            return key
    return "none"


@app.route("/campaigns/<slug>")
def campaign_detail(slug):
    campaign = Campaign.query.filter_by(slug=slug).first() or abort(404)

    groups = campaign.creator_groups
    # One cac_for() per creator, shared by the filter, the sort and the cards.
    cacs = {g.creator.id: campaign.cac_for(g.creator, _costs()) for g in groups}
    pays = campaign.pays_creators
    cost_model = _costs() if campaign in costs.campaigns() else None
    refs = {g.creator.id: _costs().in_campaign(campaign, [g.creator], g.referrals) for g in groups}
    for group in groups:
        group.referrals = refs[group.creator.id].direct
    loaded = cost_model.lines[campaign.id] if cost_model else {}
    if not any(l.cost for l in loaded.values()):
        loaded = {}

    sort = request.args.get("sort", "referrals")
    if sort not in CREATOR_SORTS and not (sort == "cac" and pays) and not (
            sort == "loaded" and loaded):
        sort = "referrals"
    # Names and CAC read lowest first by default; every other sort leads
    # with the most.
    direction = request.args.get("dir", "asc" if sort in ("name", "cac", "loaded") else "desc")
    reverse = direction != "asc"

    band_counts = {}
    if pays:
        for g in groups:
            band = cac_band(cacs[g.creator.id])
            band_counts[band] = band_counts.get(band, 0) + 1
    cac_filter = request.args.get("cac", "")
    if cac_filter not in band_counts:
        cac_filter = ""
    if cac_filter:
        groups = [g for g in groups if cac_band(cacs[g.creator.id]) == cac_filter]

    if sort == "cac":
        # Creators with no CAC to state go last whichever way it's sorted,
        # A→Z — they aren't cheaper or dearer than anyone.
        known = [g for g in groups if cacs[g.creator.id] and cacs[g.creator.id]["state"] == "ok"]
        rest = [g for g in groups if g not in known]
        known.sort(key=lambda g: (cacs[g.creator.id]["cents"], g.creator.name.lower()),
                   reverse=reverse)
        groups = known + sorted(rest, key=lambda g: g.creator.name.lower())
    elif sort == "loaded":
        def per_referral(g):
            row = loaded.get(g.creator.id)
            return row.per_signup if row else None
        known = [g for g in groups if per_referral(g) is not None]
        rest = [g for g in groups if per_referral(g) is None]
        known.sort(key=lambda g: (per_referral(g), g.creator.name.lower()), reverse=reverse)
        groups = known + sorted(rest, key=lambda g: g.creator.name.lower())
    else:
        groups = sorted(groups, key=CREATOR_SORTS[sort][1], reverse=reverse)

    # Everyone not yet delivered, grouped by how far they got rather than by
    # name: on a campaign still being worked, most of this list is people who
    # haven't been briefed, and they shouldn't be interleaved with the ones
    # who have.
    rank = {status: i for i, status in enumerate(FOLLOW_UP_ORDER)}
    outstanding = [
        p for p in campaign.participations if p.status != "content_delivered"
    ]
    outstanding.sort(key=lambda p: (rank.get(p.status, len(rank)), p.creator.name))

    return render_template(
        "campaign_detail.html",
        campaign=campaign,
        groups=groups,
        outstanding=outstanding,
        sort=sort,
        direction=direction,
        sorts={**CREATOR_SORTS, **({"cac": ("CAC", None)} if pays else {}),
               **({"loaded": ("Fully loaded CAC", None)} if loaded else {})},
        loaded=loaded,
        loaded_total=cost_model.total(campaign) if loaded else None,
        cacs=cacs,
        blended=campaign.blended_cac(_costs()),
        refs=refs,
        cac_filter=cac_filter,
        cac_bands=[(key, label, band_counts[key]) for key, label, _, _ in CAC_BANDS
                   if key in band_counts],
        total_creators=len(cacs),
    )


@app.route("/campaigns/<slug>/creators/<int:creator_id>")
def campaign_creator(slug, creator_id):
    """Everything one creator posted for one campaign."""
    campaign = Campaign.query.filter_by(slug=slug).first() or abort(404)
    creator = db.session.get(Creator, creator_id) or abort(404)
    participation = next(
        (p for p in campaign.participations if p.creator_id == creator.id), None)
    pieces = campaign.pieces_by(creator)
    if participation is None and not pieces:
        abort(404)
    return render_template(
        "campaign_creator.html",
        campaign=campaign,
        creator=creator,
        participation=participation,
        pieces=pieces,
        refs=_costs().in_campaign(campaign, [creator], campaign.referrals_for(creator)),
        loaded=_costs().line(campaign, creator) if campaign in costs.campaigns() else None,
    )


@app.route("/creators")
def creators():
    items = Creator.query.all()
    sort = request.args.get("sort", "referrals")
    keys = {
        "name": lambda c: c.name.lower(),
        "referrals": lambda c: -_costs().creator_refs(c).direct,
        "engagement": lambda c: -(c.total_engagement or 0),
        "followers": lambda c: -c.follower_count,
        "delivered": lambda c: -c.delivered_count,
    }
    lifetime = _costs().lifetime
    # Cheapest first; no referrals, or nothing spent, goes last.
    keys["cac"] = lambda c: (not lifetime[c.id].cost or lifetime[c.id].per_signup is None,
                             lifetime[c.id].per_signup or 0, c.name.lower())
    items.sort(key=keys.get(sort, keys["referrals"]))
    # The filtering itself happens in the page, as you type. `q` only travels
    # in the URL so a search survives a re-sort, a reload or a shared link.
    return render_template(
        "creators.html", creators=items, sort=sort, lifetime=lifetime,
        q=request.args.get("q", "").strip(),
    )


@app.route("/creators/<int:creator_id>")
def creator_detail(creator_id):
    creator = db.session.get(Creator, creator_id) or abort(404)
    pieces = sorted(
        creator.all_pieces, key=lambda p: (p.posted_on or date.min), reverse=True
    )
    participations = sorted(
        creator.participations,
        key=lambda p: (p.campaign.starts_on or date.min),
        reverse=True,
    )
    cost_model = _costs()
    return render_template(
        "creator_detail.html",
        lifetime=cost_model.lifetime[creator.id],
        missing_fees=cost_model.missing_fees(creator),
        creator=creator,
        pieces=pieces,
        participations=participations,
        payment_methods=payments.METHODS,
    )


@app.route("/creators/<int:creator_id>/payment", methods=["POST"])
def creator_payment(creator_id):
    """Save the profile's payment details form. Errors name the field, never
    echo the number back into a URL or a log."""
    creator = db.session.get(Creator, creator_id) or abort(404)
    if not _csrf_ok():
        abort(400)
    errors = payments.save(creator, request.form)
    if errors:
        return redirect(url_for("creator_detail", creator_id=creator.id,
                                payment_error="; ".join(errors)) + "#payment")
    return redirect(url_for("creator_detail", creator_id=creator.id, payment_saved=1)
                    + "#payment")


@app.template_filter("money")
def money_filter(cents):
    return payments.money(cents)


@app.template_filter("dollars")
def dollars_filter(cents):
    """Whole dollars, for tables of totals."""
    return f"${round((cents or 0) / 100):,}"


@app.route("/cac", methods=["GET", "POST"])
def cac_page():
    """Fully loaded CAC across campaigns, and the assumptions behind it."""
    errors = []
    if request.method == "POST":
        if not _csrf_ok():
            abort(400)
        clean, errors = costs.check(request.form)
        if not errors:
            costs.save(clean)
            return redirect(url_for("cac_page", saved=1) + "#assumptions")
    values = costs.assumptions()
    if errors:
        values.update(request.form.to_dict())
    model = costs.build()
    target = costs.assumptions().get("target_cac")
    return render_template(
        "cac.html", model=model, rows=[(c, model.total(c), model.segments(c)) for c in model.campaigns],
        fields=costs.editable(), values=values, errors=errors, saved=request.args.get("saved"),
        target=round(float(target) * 100) if target else None,
    ), (400 if errors else 200)


@app.route("/payments")
def payments_page():
    # Only campaigns whose payments creatorwise works out; ones paid from
    # invoices outside it (the softlaunch) are there for CAC, not this page.
    rows = [p for p in Payment.query.all() if p.campaign.has_pay_rules]
    by_status = {s: [] for s in ("pending", "upcoming", "paid")}
    for p in rows:
        by_status.setdefault(p.status, []).append(p)
    by_status["pending"].sort(key=lambda p: (p.due_on or date.max, p.creator.name))
    by_status["upcoming"].sort(key=lambda p: (p.due_on or date.max, p.creator.name))
    by_status["paid"].sort(key=lambda p: (p.paid_on or date.min, p.creator.name), reverse=True)
    totals = {s: sum(p.total_cents for p in by_status[s] if p.amount_known) for s in by_status}
    return render_template("payments.html", by_status=by_status, totals=totals)


@app.route("/payments/<int:payment_id>/status", methods=["POST"])
def payment_status(payment_id):
    p = db.session.get(Payment, payment_id) or abort(404)
    if not _csrf_ok():
        abort(400)
    if request.form.get("status") == "paid":
        payments.mark_paid(p, date.today())
    else:
        payments.mark_unpaid(p, date.today())
    db.session.commit()
    return redirect(url_for("payments_page"))


@app.route("/ugc/<int:piece_id>")
def ugc_detail(piece_id):
    piece = db.session.get(UgcPiece, piece_id) or abort(404)
    posts = sorted(piece.posts, key=lambda p: -(p.views or 0))
    snapshots = sorted(piece.referral_snapshots, key=lambda s: s.window_days)
    return render_template(
        "ugc_detail.html", piece=piece, posts=posts, snapshots=snapshots,
        stored=media.listing(_media_folder(), piece.id),
    )


@app.route("/inbox")
def inbox():
    pending = InboxItem.query.filter_by(status="pending").order_by(
        InboxItem.received_on.desc()
    ).all()
    recent = InboxItem.query.filter(InboxItem.status != "pending").order_by(
        InboxItem.id.desc()
    ).limit(20).all()
    return render_template(
        "inbox.html",
        pending=pending,
        recent=recent,
        all_campaigns=Campaign.query.order_by(Campaign.starts_on.desc()).all(),
        scanner=scan_lib.status(),
    )


@app.route("/inbox/<int:item_id>/accept", methods=["POST"])
def inbox_accept(item_id):
    item = db.session.get(InboxItem, item_id) or abort(404)
    campaign_id = request.form.get("campaign_id", type=int) or item.campaign_id
    try:
        inbox_lib.accept(item, campaign_id=campaign_id)
    except ValueError as exc:
        return redirect(url_for("inbox", error=str(exc)))
    return redirect(url_for("inbox"))


@app.route("/inbox/<int:item_id>/dismiss", methods=["POST"])
def inbox_dismiss(item_id):
    item = db.session.get(InboxItem, item_id) or abort(404)
    item.status = "dismissed"
    db.session.commit()
    return redirect(url_for("inbox"))


@app.route("/inbox/scan", methods=["POST"])
def inbox_scan():
    """The "Scan now" button. Synchronous — a scan is a handful of API calls."""
    if not gmail.is_configured():
        return redirect(url_for("inbox", error="Gmail is not configured"))
    run = scan_lib.run_scan(trigger="manual")
    return redirect(url_for("inbox", scanned=run.id))


@app.route("/api/scan", methods=["POST"])
def api_scan():
    """Trigger a scan from outside — for an external cron, or to test credentials.

    Shares INGEST_TOKEN with /api/ingest: both are the same privilege (write to
    the review queue), so a second secret would be bookkeeping without a benefit.
    """
    expected = os.environ.get("INGEST_TOKEN")
    if not expected:
        return jsonify(error="scan disabled: INGEST_TOKEN not set"), 503
    if request.headers.get("Authorization") != f"Bearer {expected}":
        return jsonify(error="unauthorized"), 401
    if not gmail.is_configured():
        return jsonify(error="gmail not configured: GMAIL_* env vars missing"), 503

    run = scan_lib.run_scan(trigger="manual")
    return jsonify(
        status=run.status,
        messages_seen=run.messages_seen,
        queued=run.queued,
        duplicates=run.duplicates,
        skipped=run.skipped,
        error=run.error,
    ), (200 if run.status == "ok" else 502)


@app.route("/api/gmail/check", methods=["POST"])
def api_gmail_check():
    """Does the refresh token work? Reads the account profile, no mail."""
    expected = os.environ.get("INGEST_TOKEN")
    if not expected:
        return jsonify(error="disabled: INGEST_TOKEN not set"), 503
    if request.headers.get("Authorization") != f"Bearer {expected}":
        return jsonify(error="unauthorized"), 401
    if not gmail.is_configured():
        return jsonify(configured=False,
                       error="GMAIL_CLIENT_ID / _SECRET / _REFRESH_TOKEN not all set"), 503
    try:
        return jsonify(configured=True, account=gmail.check(), query=gmail.query())
    except gmail.GmailError as exc:
        return jsonify(configured=True, error=str(exc)), 502


@app.route("/api/ingest", methods=["POST"])
def api_ingest():
    """Receive scanned emails from the periodic inbox job.

    Fails closed: with no INGEST_TOKEN configured the endpoint is disabled
    outright, so a public deployment can't be written to by strangers.
    """
    expected = os.environ.get("INGEST_TOKEN")
    if not expected:
        return jsonify(error="ingest disabled: INGEST_TOKEN not set"), 503
    if request.headers.get("Authorization") != f"Bearer {expected}":
        return jsonify(error="unauthorized"), 401

    payload = request.get_json(silent=True) or {}
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return jsonify(error="expected {\"messages\": [...]}"), 400

    queued, skipped, duplicates = 0, 0, 0
    for m in messages:
        if not m.get("message_id"):
            skipped += 1
            continue
        received = m.get("received_on")
        if isinstance(received, str):
            try:
                received = date.fromisoformat(received[:10])
            except ValueError:
                received = None
        item, created = inbox_lib.ingest_message(
            message_id=m["message_id"],
            sender=m.get("sender"),
            subject=m.get("subject"),
            body=m.get("body") or "",
            received_on=received,
        )
        if created:
            queued += 1
        elif item is not None:
            duplicates += 1
        else:
            skipped += 1

    return jsonify(queued=queued, duplicates=duplicates, skipped_no_links=skipped)


@app.route("/healthz")
def healthz():
    """Liveness probe — Contextone uses this to tell if the container is up."""
    return jsonify(status="ok")


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
