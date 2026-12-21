"""Process one intake job or requeue a specific exhausted delivery."""

import argparse

from app.db import SessionLocal
from app.intake import process_one, replay_dead
from app.models import utcnow


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-dead", metavar="EVENT_ID")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        if args.replay_dead:
            if not replay_dead(db, args.replay_dead, utcnow()):
                parser.exit(1, "Event is missing or not eligible for replay\n")
            result = (args.replay_dead, "pending")
        else:
            result = process_one(db, utcnow())
    print(result or "No pending event")


if __name__ == "__main__":
    main()
