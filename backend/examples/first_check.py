"""Run from backend/ with python -m examples.first_check [scenario]."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import get_args

from app.rules import RuleSpec, evaluate
from app.scenarios import Scenario, fixture


def collect(scenario: Scenario) -> dict[str, object]:
    anchor = datetime(2026, 1, 1, 9, tzinfo=UTC)
    now = anchor + timedelta(minutes=10)
    deals, orders = fixture(scenario, anchor, now)
    if not deals.healthcheck() or not orders.healthcheck():
        return {"scenario": scenario, "available": False, "deals": [], "total_rub": None}

    rule = RuleSpec()
    targets = orders.fetch_entities()
    rows = []
    total = Decimal("0.00")
    for deal in deals.fetch_entities():
        result = evaluate(rule, deal, targets, now)
        rows.append({
            "id": deal.external_id,
            "outcome": str(result.outcome),
            "amount_at_risk": f"{result.value_at_risk:.2f}",
        })
        total += result.value_at_risk
    return {"scenario": scenario, "available": True, "deals": rows, "total_rub": f"{total:.2f}"}


def show(scenario: Scenario) -> None:
    result = collect(scenario)
    print(f"[{scenario}]")
    if not result["available"]:
        print("UNKNOWN - no fresh comparison. No incident history is stored in this example.")
        return

    print(f"{'Deal':<8}{'Outcome':<25}{'At risk (RUB)':>14}")
    for deal in result["deals"]:
        print(f"{deal['id']:<8}{deal['outcome']:<25}{deal['amount_at_risk']:>14}")
    print(f"{'Total for this sample':<33}{result['total_rub']:>14}")


def main() -> None:
    scenarios = get_args(Scenario)
    parser = argparse.ArgumentParser(description="Compare synthetic deals and orders in memory.")
    parser.add_argument("scenario", choices=scenarios, nargs="?", help="Omit to run all examples.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    args = parser.parse_args()
    names = [args.scenario] if args.scenario else scenarios
    if args.json:
        print(json.dumps([collect(name) for name in names]))
        return
    for name in names:
        show(name)
        print()


if __name__ == "__main__":
    main()
