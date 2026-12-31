"""The README example should work with Pydantic alone and never query a live connector."""

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def run_example(*args):
    return subprocess.run(
        [sys.executable, "-m", "examples.first_check", *args],
        cwd=BACKEND,
        check=True,
        text=True,
        capture_output=True,
        timeout=20,
    ).stdout


def test_baseline_shows_each_deal_and_the_amount_difference():
    text = run_example("baseline")
    rows = [line.split() for line in text.splitlines() if line.startswith("582")]
    assert rows == [
        ["5821", "missing_target", "184000.00"],
        ["5822", "healthy_match", "0.00"],
        ["5823", "wrong_amount", "10000.00"],
    ]
    assert "194000.00" in text
    assert "UNKNOWN" not in text


def test_demo_distinguishes_late_pending_and_unavailable():
    blocks = dict(block.split("\n", 1) for block in run_example().strip().split("\n\n"))
    assert len(blocks) == 7
    assert blocks["[healthy]"].count("healthy_match") == 3
    assert "duplicate_target" in blocks["[duplicate]"]
    assert "10000.00" in blocks["[wrong_amount]"]
    assert "synchronization_delay" in blocks["[delay]"]
    assert "pending" in blocks["[pending]"]
    outage = blocks["[outage]"]
    assert "UNKNOWN" in outage
    assert "582" not in outage
    assert "0.00" not in outage


def test_json_output_is_valid_and_preserves_availability_and_money() -> None:
    import json

    baseline = json.loads(run_example("--json", "baseline"))
    assert len(baseline) == 1
    assert baseline[0]["scenario"] == "baseline"
    assert baseline[0]["available"] is True
    assert baseline[0]["total_rub"] == "194000.00"
    assert all(isinstance(deal["amount_at_risk"], str) for deal in baseline[0]["deals"])

    outage = json.loads(run_example("--json", "outage"))
    assert outage == [{"scenario": "outage", "available": False, "deals": [], "total_rub": None}]

    all_scenarios = json.loads(run_example("--json"))
    assert len(all_scenarios) == 7
    assert all_scenarios[0]["scenario"] == "baseline"
