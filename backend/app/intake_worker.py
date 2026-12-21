"""Process one intake job or requeue a specific exhausted delivery."""

import argparse

from app.db import SessionLocal
from app.intake import process_one, replay_dead
from app.intake_reconciliation import process_reconciliation_batch
from app.models import utcnow
from app.scenarios import SCENARIOS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-dead", metavar="EVENT_ID")
    parser.add_argument("--reconcile-demo", choices=[scenario["id"] for scenario in SCENARIOS])
    args = parser.parse_args()
    if args.replay_dead and args.reconcile_demo:
        parser.error("Choose either replay or reconciliation")
    with SessionLocal.begin() as db:
        if args.replay_dead:
            if not replay_dead(db, args.replay_dead, utcnow()):
                parser.exit(1, "Event is missing or not eligible for replay\n")
            result = (args.replay_dead, "pending")
        elif args.reconcile_demo:
            result = process_reconciliation_batch(db, utcnow(), args.reconcile_demo)
        else:
            result = process_one(db, utcnow())
    print(result or "No pending event")


if __name__ == "__main__":
    main()
