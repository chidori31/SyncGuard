# SyncGuard

[По-русски](README.md) · [Integration contracts](docs/INTEGRATION_CONTRACTS.md) · [Checks](https://github.com/chidori31/SyncGuard/actions/workflows/ci.yml) · [MIT](LICENSE)

**Did a won Bitrix24 deal turn into a matching order in 1C?** SyncGuard reads both systems, checks references, amounts and deadlines, and keeps the evidence for each incident.

**[Try the deadline rule in your browser](https://chidori31.github.io/chidori31/syncguard/deadlines/#delay-5-5821).** The order for deal 5821 arrived after six minutes. The amount matches, but the five-minute limit flags a delay. Add one minute and check the result. The demo has seven synthetic scenarios in English and Russian. [Download both languages for offline use](https://chidori31.github.io/chidori31/assets/syncguard.zip).

The local demo includes synthetic REST and OData services. You can try it without a Bitrix24 or 1C account. The local dashboard is in Russian.

**[Three deals](https://chidori31.github.io/chidori31/syncguard/#checks-baseline) → [1C outage](https://chidori31.github.io/chidori31/syncguard/#checks-outage) → [Recovery](https://chidori31.github.io/chidori31/syncguard/#checks-healthy).** An HTTP 503 returns no fresh observations. Two discrepancies worth ₽194,000 stay open until a successful check confirms the corrected orders. Explore recorded results from the synthetic demo in your browser.

![Three synthetic deals with a missing order and one amount mismatch](docs/images/dashboard.png)

## Get the example

```sh
git clone https://github.com/chidori31/SyncGuard.git
cd SyncGuard
```

Choose the Python example below or [start the full dashboard](#run-a-reconciliation).

## Try the rules without Docker

Start in the repository root with a clean Python 3.12 virtual environment activated. The [small example](backend/examples/first_check.py) needs only Pydantic and its dependencies. After installation it runs entirely in memory. The table is the default; add `--json` for machine-readable output.

```sh
cd backend
python -m pip install -c constraints.txt pydantic
python -m examples.first_check baseline
python -m examples.first_check --json baseline
```

```text
[baseline]
Deal    Outcome                   At risk (RUB)
5821    missing_target                184000.00
5822    healthy_match                      0.00
5823    wrong_amount                   10000.00
Total for this sample                 194000.00
```

Omit `baseline` to see all seven independent [fixtures](backend/app/scenarios.py). The [same rule](backend/app/rules.py) reports `pending` two minutes into a five-minute window, and `synchronization_delay` when the order arrives in minute six. A late order can have the correct amount. With `outage` the example prints `UNKNOWN` and no total. It has no database or incident history.

Return to the repository root with `cd ..` for the full HTTP demo.

[Check all seven expected results](CONTRIBUTING.md#check-a-result) or [report a difference](https://github.com/chidori31/SyncGuard/issues/new?template=check.yml) using synthetic data. In the full demo, include the order of your checks. Earlier incidents remain open during an outage.

## Run a reconciliation

Use Docker with Linux containers and Docker Compose v2 or newer. From the repository root run

```sh
docker compose up -d --build --wait
```

Open the [dashboard](http://127.0.0.1:3000). Keep the HTTP simulator selected. Choose each scenario in order and click **Запустить демо-проверку** to run the check.

| Scenario | What the check establishes | Open incidents | Value at risk |
| --- | --- | ---: | ---: |
| Исходное демо | Both systems answered. One order is missing and another has the wrong amount. | 2 | 194,000 RUB |
| 1С недоступна | The target returned HTTP 503. The result is `UNKNOWN`. Previous findings stay open. | 2 | 194,000 RUB |
| Восстановление | The target is available and all three deals match. | 0 | 0 RUB |

### Where the 194,000 comes from

For deal **5821** the complete lookup returned zero orders after the five-minute deadline. That accounts for the full 184,000 RUB. Deal **5822** matches. For **5823** the order is 90,000 RUB against a 100,000 RUB deal. Only the 10,000 RUB difference counts. All figures come from [synthetic fixtures](backend/app/scenarios.py).

[Inspect the evidence for deal 5821](docs/images/missing-order.png). The connector status, lookup completeness and number of matches explain why a successful read can still lead to an incident.

## Reproduce the checks from a terminal

In Bash, run the three calls against the local demo. Each call changes the demo state. The dashboard response includes `open_incidents` and `business_value_at_risk`.

```bash
for scenario in baseline outage healthy
do
  curl -fsS -H 'Content-Type: application/json' \
    -d "{\"scenario\":\"$scenario\",\"transport\":\"http\"}" \
    http://127.0.0.1:3000/api/demo/run
  echo
  curl -fsS http://127.0.0.1:3000/api/dashboard
  echo
done
```

The [HTTP acceptance test](tools/verify_stack.py) also checks retries, duplicates, missed deadlines and incident reopening. See the [API reference](http://127.0.0.1:8000/docs) and [development guide](CONTRIBUTING.md).

Stop the stack with `docker compose down`. The PostgreSQL volume retains the demo history.

## Scope

SyncGuard uses FastAPI, PostgreSQL and a React dashboard. It records discrepancies locally and never writes orders to the source systems. The supplied 1C field names describe the demo contract. Check your own metadata before mapping a different installation. Keep this prototype on loopback. It lacks production authentication and tenant access controls.
