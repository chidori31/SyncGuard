"""Relay committed notifications or consume one hint with PostgreSQL fallback."""

import argparse
import os

from pika.exceptions import AMQPError

from app.db import SessionLocal
from app.intake_broker import broker_channel, publish_one, receive_one
from app.intake_reconciliation import process_reconciliation_batch
from app.models import utcnow
from app.scenarios import SCENARIOS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["publish", "work"])
    parser.add_argument("--scenario", choices=[scenario["id"] for scenario in SCENARIOS], default="baseline")
    args = parser.parse_args()
    url = os.getenv("RABBITMQ_URL")
    if not url:
        parser.error("RABBITMQ_URL is required")

    try:
        with broker_channel(url) as channel:
            if args.operation == "publish":
                with SessionLocal.begin() as db:
                    result = publish_one(db, channel)
                print(result or "No pending wake-up")
                return
            result = receive_one(channel, SessionLocal, args.scenario)
    except AMQPError:
        if args.operation == "publish":
            parser.exit(1, "RabbitMQ unavailable; wake-up remains in PostgreSQL\n")
        result = None

    if result is None:
        with SessionLocal.begin() as db:
            result = process_reconciliation_batch(db, utcnow(), args.scenario)
    print(result or "No pending event")


if __name__ == "__main__":
    main()
