"""Preview, confirm, inspect and close operator-owned Direct Kite books."""

import argparse
import getpass
import json
from dataclasses import asdict

from src.engine.direct_kite_book_exit import evaluate_open_book, reconcile_flat_book, renew_live_approval, unwind_book
from src.engine.direct_kite_books import (
    BookSafetyError, confirm_book, get_book, list_books, list_candidates, payoff, preview_book,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "confirm"):
        command = commands.add_parser(name)
        command.add_argument("trade_ids", nargs="+", type=int)
        command.add_argument("--stop-rupees", required=True, type=float)
        command.add_argument("--allow-live", action="store_true", help="Approve this book for gated live exits")
        if name == "confirm":
            command.add_argument("--fingerprint", required=True)
            command.add_argument("--operator", default=getpass.getuser())
    commands.add_parser("list")
    commands.add_parser("candidates")
    for name in ("show", "evaluate", "unwind", "reconcile-flat", "renew-live"):
        command = commands.add_parser(name)
        command.add_argument("book_id", type=int)
        if name in ("unwind", "reconcile-flat", "renew-live"):
            command.add_argument("--confirm-book-id", required=True, type=int)
    args = parser.parse_args()

    try:
        if args.command == "list":
            result = list_books()
        elif args.command == "candidates":
            result = list_candidates()
        elif args.command == "show":
            book, legs = get_book(args.book_id)
            result = {**book, "legs": legs, "payoff": asdict(payoff(legs))}
        else:
            from src.engine.live_trading import get_kite_client

            if args.command in ("unwind", "reconcile-flat", "renew-live") and args.confirm_book_id != args.book_id:
                raise BookSafetyError("Book ID confirmation does not match")
            kite = get_kite_client()
            if not kite:
                raise BookSafetyError("Kite session unavailable")
            if args.command == "preview":
                result = preview_book(kite, args.trade_ids, args.stop_rupees, auto_exit=args.allow_live)
            elif args.command == "confirm":
                result = {"book_id": confirm_book(
                    kite, args.trade_ids, args.stop_rupees, args.fingerprint, args.operator, auto_exit=args.allow_live,
                )}
            elif args.command == "evaluate":
                result = evaluate_open_book(kite, args.book_id)
            elif args.command == "unwind":
                result = {"closed": unwind_book(kite, args.book_id, f"Operator unwind requested by {getpass.getuser()}")}
            elif args.command == "renew-live":
                renew_live_approval(kite, args.book_id, getpass.getuser())
                result = {"book_id": args.book_id, "live_approval_renewed": True}
            else:
                reconcile_flat_book(kite, args.book_id)
                result = {"closed": True}
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    except (BookSafetyError, KeyError, ValueError) as exc:
        parser.exit(1, f"Direct Kite book requires review. {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
