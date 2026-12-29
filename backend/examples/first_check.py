"""Run from backend/ with python -m examples.first_check [scenario]."""

import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import get_args

from app.rules import RuleSpec, evaluate
from app.scenarios import Scenario, fixture


def show(scenario: Scenario) -> None:
    anchor = datetime(2026, 1, 1, 9, tzinfo=UTC)
    now = anchor + timedelta(minutes=10)
    deals, orders = fixture(scenario, anchor, now)
    print(f"[{scenario}]")
    if not deals.healthcheck() or not orders.healthcheck():
        print("UNKNOWN - no fresh comparison. No incident history is stored in this example.")
        return

    rule = RuleSpec()
    targets = orders.fetch_entities()
    total = Decimal("0.00")
    print(f"{'Deal':<8}{'Outcome':<25}{'At risk (RUB)':>14}")
    for deal in deals.fetch_entities():
        result = evaluate(rule, deal, targets, now)
        print(f"{deal.external_id:<8}{result.outcome:<25}{result.value_at_risk:>14.2f}")
        total += result.value_at_risk
    print(f"{'Total for this sample':<33}{total:>14.2f}")


def main() -> None:
    scenarios = get_args(Scenario)
    parser = argparse.ArgumentParser(description="Compare synthetic deals and orders in memory.")
    parser.add_argument("scenario", choices=scenarios, nargs="?", help="Omit to run all examples.")
    args = parser.parse_args()
    for name in [args.scenario] if args.scenario else scenarios:
        show(name)
        print()


if __name__ == "__main__":
    main()
