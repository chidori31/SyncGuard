"""Check trial completeness and report medians across repetitions."""

import json
import sys
from pathlib import Path
from statistics import median


def trial(path, vus):
    metrics, run = [json.loads(line) for line in path.read_text("utf-8-sig").splitlines()]
    checks = metrics["checks"]["values"]
    if (
        checks["passes"] != 200
        or checks["fails"]
        or run["vus"] != vus
        or run["counts"] != {"processed": 200}
        or run["intake"][-1][3] != 200
    ):
        raise ValueError(f"Incomplete trial {path}")
    latency = metrics["http_req_duration"]["values"]
    samples = run["intake"] + run["drain"]
    return dict(
        rps=metrics["http_reqs"]["values"]["rate"],
        eps=run["eps"],
        drain_s=run["drain_s"],
        p50=latency["med"],
        p95=latency["p(95)"],
        p99=latency["p(99)"],
        error_rate=metrics["http_req_failed"]["values"]["rate"],
        mean_host_cpu=sum(row[0] for row in samples) / len(samples),
        max_host_gib=max(row[1] for row in samples) / 2**30,
        peak_pg_sessions=max(row[2] for row in samples),
        peak_pending=max(row[3] for row in samples),
    )


def summarize(root):
    for vus in (1, 4, 12):
        trials = [trial(root / f"k6-{vus}-{i}.jsonl", vus) for i in range(1, 4)]
        yield dict(
            vus=vus, trials=trials, medians={key: round(median(row[key] for row in trials), 3) for key in trials[0]}
        )


if __name__ == "__main__":
    print(json.dumps(list(summarize(Path(sys.argv[1]))), indent=2))
