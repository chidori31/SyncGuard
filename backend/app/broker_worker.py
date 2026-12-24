"""Relay committed notifications or consume one hint with PostgreSQL fallback."""

import argparse
import os
from time import sleep

from pika.exceptions import AMQPError
from sqlalchemy.exc import OperationalError

from app.core import event
from app.db import SessionLocal
from app.intake_broker import broker_channel, publish_one, receive_one
from app.intake_reconciliation import process_reconciliation_batch
from app.models import utcnow
from app.scenarios import SCENARIOS


def run_relay(url):
    delay = 1
    while True:
        try:
            with broker_channel(url) as channel:
                while True:
                    with SessionLocal.begin() as db:
                        result = publish_one(db, channel)
                    delay = 1
                    if result is None:
                        channel.connection.sleep(1)
                    else:
                        channel.connection.process_data_events()
        except (AMQPError, OperationalError) as exc:
            event(
                "intake_relay_retry",
                dependency="postgresql" if isinstance(exc, OperationalError) else "rabbitmq",
                delay_seconds=delay,
            )
            sleep(delay)
            delay = min(delay * 2, 30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["publish", "relay", "work"])
    parser.add_argument("--scenario", choices=[scenario["id"] for scenario in SCENARIOS], default="baseline")
    args = parser.parse_args()
    url = os.getenv("RABBITMQ_URL")
    if not url:
        parser.error("RABBITMQ_URL is required")
    if args.operation == "relay":
        try:
            run_relay(url)
        except KeyboardInterrupt:
            return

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
