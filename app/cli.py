"""Administration commands. Run them inside the API container, for example:

    docker compose exec api python -m app.cli create-user --email you@example.com --name "Your Name"
    docker compose exec api python -m app.cli create-token --email you@example.com --name "Pixel 8"

Pro Forever is sold only during a lifetime offer (a "Founding member" run, or any promo):

    python -m app.cli lifetime-offer status
    python -m app.cli lifetime-offer start --label "Founding member" --spots 500 [--price 10500] [--days 90 | --until 2027-03-31]
    python -m app.cli lifetime-offer update --spots 300 [--label ...] [--price ...] [--until ... | --days ... | --no-end]
    python -m app.cli lifetime-offer stop

There is no public sign-up. Accounts are made here, by whoever runs the server.
"""

import argparse
import getpass
import sys
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.db import get_sessionmaker
from app.services import auth, plans
from app.services.statement_parser import purge_provider_request


def _password_twice() -> str:
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat it: "):
        raise SystemExit("The two passwords differ.")
    return first


def _user_id(db, email: str):
    user_id = db.execute(
        text("SELECT id FROM users WHERE lower(email) = :e"), {"e": auth.normalise_email(email)}
    ).scalar_one_or_none()
    if user_id is None:
        raise SystemExit(f"No user with email {email!r}.")
    return user_id


def _ends_at(args: argparse.Namespace) -> datetime | None:
    """--until YYYY-MM-DD means the end of that day in Nairobi; --days N means N days from now."""
    if getattr(args, "until", None):
        day = date.fromisoformat(args.until)
        nairobi_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=ZoneInfo("Africa/Nairobi"))
        return nairobi_end.astimezone(UTC)
    if getattr(args, "days", None):
        return datetime.now(UTC) + timedelta(days=args.days)
    return None


def _print_offers(report: dict) -> None:
    if not report["offers"]:
        print("No lifetime offers yet. Pro Forever is not on sale.")
        return
    for o in report["offers"]:
        ends = o["ends_at"][:16].replace("T", " ") + " UTC" if o["ends_at"] else "no end date"
        print(
            f"[{o['status'].upper():7}] {o['label']}: KES {o['price_minor'] // 100:,}"
            f" · {o['sold']} sold, {o['held']} held, {o['spots_left']} of {o['spots_total']} left · {ends}"
        )


def _lifetime_offer(db, args: argparse.Namespace) -> None:
    price = args.price * 100 if getattr(args, "price", None) else None
    if args.action == "status":
        _print_offers(plans.offer_report(db))
    elif args.action == "start":
        report = plans.start_offer(
            db, label=args.label, spots=args.spots, price_minor=price, ends_at=_ends_at(args)
        )
        _print_offers(report)
        print()
        print("Pro Forever is on sale now.")
    elif args.action == "update":
        report = plans.update_offer(
            db,
            spots=args.spots,
            label=args.label,
            price_minor=price,
            ends_at=_ends_at(args),
            clear_end=args.no_end,
        )
        _print_offers(report)
    elif args.action == "stop":
        print("Stopped. Pro Forever is off sale." if plans.stop_offer(db) else "No offer was running.")


def _signups_by_source(db, days: int, details: bool) -> None:
    """Sign-ups per "how did you hear about us" answer, and how many of them paid."""
    rows = db.execute(
        text(
            """
            SELECT COALESCE(u.heard_from, '(not answered)') AS source,
                   count(*) AS signups,
                   count(*) FILTER (WHERE p.paid) AS paid,
                   count(*) FILTER (WHERE p.lifetime) AS lifetime,
                   count(*) FILTER (WHERE NOT p.paid AND u.trial_ends_at > now()) AS trialing
            FROM users u
            LEFT JOIN LATERAL (
                SELECT bool_or(b.status = 'paid') IS TRUE AS paid,
                       bool_or(b.status = 'paid' AND b.plan = 'lifetime') IS TRUE AS lifetime
                FROM billing_payments b WHERE b.user_id = u.id
            ) p ON true
            WHERE u.created_at > now() - make_interval(days => :d)
            GROUP BY 1
            ORDER BY signups DESC, source
            """
        ),
        {"d": days},
    ).all()
    if not rows:
        print(f"No sign-ups in the last {days} days.")
        return
    total = sum(r.signups for r in rows)
    print(f"Sign-ups in the last {days} days: {total}")
    print()
    print(f"{'source':16} {'signups':>8} {'share':>6} {'paid':>6} {'conv':>6} {'forever':>8} {'trialing':>9}")
    for r in rows:
        share = f"{100 * r.signups / total:.0f}%"
        conv = f"{100 * r.paid / r.signups:.0f}%" if r.signups else "-"
        print(f"{r.source:16} {r.signups:>8} {share:>6} {r.paid:>6} {conv:>6} {r.lifetime:>8} {r.trialing:>9}")
    if details:
        detail_rows = db.execute(
            text(
                "SELECT heard_from, lower(btrim(heard_from_detail)) AS detail, count(*) AS n FROM users"
                " WHERE created_at > now() - make_interval(days => :d) AND heard_from_detail IS NOT NULL"
                " GROUP BY 1, 2 ORDER BY 1, n DESC"
            ),
            {"d": days},
        ).all()
        if detail_rows:
            print()
            print("What people typed:")
            for r in detail_rows:
                print(f"  {r.heard_from:12} {r.n:>4}  {r.detail}")


def run(args: argparse.Namespace) -> None:
    with get_sessionmaker()() as db:
        if args.command == "create-user":
            auth.create_user(db, args.email, args.name, _password_twice())
            print(f"Created {args.email}.")
        elif args.command == "reset-password":
            auth.set_password(db, args.email, _password_twice())
            print("Password changed. Every existing session was signed out.")
        elif args.command == "create-token":
            token = auth.create_api_token(db, _user_id(db, args.email), args.name)
            print(f"\nToken for {args.name!r} (shown once, store it now):\n\n    {token}\n")
        elif args.command == "revoke-token":
            revoked = auth.revoke_api_token(db, _user_id(db, args.email), args.name)
            print("Revoked." if revoked else "No active token with that name.")
        elif args.command == "list-users":
            for email, name, active in db.execute(text("SELECT email, display_name, is_active FROM users ORDER BY email")):
                print(f"{email}\t{name}\t{'active' if active else 'DISABLED'}")
        elif args.command == "list-provider-requests":
            rows = db.execute(
                text(
                    "SELECT id, category, institution_name, status, sample_pdf_path, created_at"
                    " FROM provider_requests ORDER BY created_at DESC"
                )
            )
            for rid, cat, inst, st, path, created in rows:
                print(f"{rid}\t{cat}\t{inst}\t{st}\t{path or '-'}\t{created:%Y-%m-%d}")
        elif args.command == "purge-provider-request":
            ok = purge_provider_request(db, UUID(args.id))
            print("Purged sample PDF and marked request purged." if ok else "Request ID not found.")
        elif args.command == "signups-by-source":
            _signups_by_source(db, args.days, args.details)
        elif args.command == "lifetime-offer":
            _lifetime_offer(db, args)
        db.commit()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-user", help="create an account")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    reset = sub.add_parser("reset-password", help="set a new password and sign the user out everywhere")
    reset.add_argument("--email", required=True)
    token = sub.add_parser("create-token", help="make an ingest token for a phone")
    token.add_argument("--email", required=True)
    token.add_argument("--name", required=True, help="a label such as the phone's name")
    revoke = sub.add_parser("revoke-token", help="disable a token, e.g. a lost phone")
    revoke.add_argument("--email", required=True)
    revoke.add_argument("--name", required=True)
    sub.add_parser("list-users", help="show every account")
    sub.add_parser("list-provider-requests", help="list requested banks/MMFs and quarantined sample PDFs")
    purge_req = sub.add_parser("purge-provider-request", help="delete quarantined PDF after adding support")
    purge_req.add_argument("--id", required=True, help="provider_requests UUID")

    source = sub.add_parser("signups-by-source", help="where new users heard about SyncHela, and who paid")
    source.add_argument("--days", type=int, default=30)
    source.add_argument("--details", action="store_true", help="also list what people typed (Other, AI, Friend)")

    offer = sub.add_parser("lifetime-offer", help="run a Pro Forever promo (Founding member etc.)")
    offer_sub = offer.add_subparsers(dest="action", required=True)
    offer_sub.add_parser("status", help="show the running offer and past ones")
    start = offer_sub.add_parser("start", help="start a new offer (stops any running one)")
    start.add_argument("--label", default="Founding member")
    start.add_argument("--spots", type=int, required=True)
    start.add_argument("--price", type=int, help="whole KES, default 10500")
    start_end = start.add_mutually_exclusive_group()
    start_end.add_argument("--until", help="last day, YYYY-MM-DD (Nairobi)")
    start_end.add_argument("--days", type=int, help="runs this many days from now")
    update = offer_sub.add_parser("update", help="change the running offer")
    update.add_argument("--spots", type=int)
    update.add_argument("--label")
    update.add_argument("--price", type=int, help="whole KES")
    update_end = update.add_mutually_exclusive_group()
    update_end.add_argument("--until", help="last day, YYYY-MM-DD (Nairobi)")
    update_end.add_argument("--days", type=int, help="ends this many days from now")
    update_end.add_argument("--no-end", action="store_true", help="remove the end date")
    offer_sub.add_parser("stop", help="take Pro Forever off sale")

    try:
        run(parser.parse_args(argv))
    except ValueError as problem:
        sys.exit(str(problem))
    except IntegrityError:
        sys.exit("That already exists (an account with that email, or a token with that name).")


if __name__ == "__main__":
    main()