# Development

Use Python 3.12, Node 22+, Docker Compose v2 and PostgreSQL 17. See README for setup.

## Check a result

[Report an unexpected check](https://github.com/chidori31/SyncGuard/issues/new?template=check.yml) in English or Russian. Use the [Python example](README.en.md#try-the-rules-without-docker) or the [local dashboard](README.en.md#run-a-reconciliation). Please use only synthetic data. Report security issues [privately](SECURITY.md).

Run `python -m examples.first_check` from `backend/` to compare the seven independent examples.

| Scenario | What to look for | Total at risk (RUB) |
| --- | --- | ---: |
| `baseline` | 5821 missing, 5823 amount mismatch | 194000.00 |
| `healthy` | Three matching orders | 0.00 |
| `duplicate` | Two orders for 5821 | 184000.00 |
| `wrong_amount` | 5823 differs by 10000.00 | 10000.00 |
| `delay` | 5821 matches after its five-minute deadline | 0.00 |
| `pending` | 5821 still has three minutes left | 0.00 |
| `outage` | UNKNOWN | No total |

If you report an outage, include the order of the checks. The Python example has no history. In the full demo with a fresh database, running `baseline` followed by `outage` leaves two incidents open. The dashboard still shows 194000.00 RUB from those incidents. The failed read contributes no new observations. Running `healthy` closes both.

## Verify a change

Before committing, run `python -m ruff check .`, `python -m ruff format --check .`, the full pytest suite with TEST_DATABASE_URL, and `npm ci && npm run build` inside frontend. Run `python tools/verify_stack.py` after changing connector contracts or orchestration; this changes local demo incidents and restores the baseline scenario at the end.

Database tests create isolated random schemas, including migration upgrade/downgrade tests. Never point tests at a customer database. Schema changes require an Alembic migration and meaningful PostgreSQL verification.

Keep monetary values as Decimal and timestamps timezone-aware. Missing or incomplete upstream reads must remain UNKNOWN; they must not close existing incidents. Do not move AI calls into runtime business logic.

CI uses the documented v7 actions: [checkout](https://github.com/actions/checkout), [setup-python](https://github.com/actions/setup-python), [setup-node](https://github.com/actions/setup-node). Package constraints in backend/constraints.txt record the tested environment; update them deliberately and validate on both host and container. Optional platform-specific dependencies may resolve separately.

Qwen reviews selected synthetic source through tools/ai_helper.py. Read AGENTS.md, independently verify suggestions, and record accepted/rejected decisions under docs/reviews. Credentials belong in process environment, never source, prompts, fixtures or Git history.
