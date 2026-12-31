# Is the order missing, or did the lookup fail?

[По-русски](INTEGRATION_CONTRACTS.md) · [Run the local demo](../README.en.md#run-a-reconciliation) · [See the outage in your browser](https://chidori31.github.io/chidori31/syncguard/#checks-outage)

SyncGuard reads won deals from a Bitrix24 simulator and orders from a 1C simulator over HTTP. It records discrepancies locally. All the examples below use synthetic data.

## Read the evidence in one minute

Run this command from the repository root with Python 3. It reads two adjacent checks from the [recorded HTTP test](acceptance-http.json) using only the standard library. The command works offline and leaves the database untouched.

```sh
python -c "import json, pathlib; rows = json.loads(pathlib.Path('docs/acceptance-http.json').read_text(encoding='utf-8'))['checks']; print(*(r['scenario'] + ' ' + r['status'] + ' ' + str(r['diagnostics']['target']) for r in rows[3:5]), sep='\n')"
```

| Check | Result | 1C requests | Retries | Pages read | Lookup complete |
| --- | --- | ---: | ---: | ---: | --- |
| 4 · baseline | `BROKEN` | 1 | 0 | 1 | yes |
| 5 · outage | `UNKNOWN` | 3 | 2 | 0 | no |

**Check 4.** Both connectors completed the read. The five-minute deadline passed for deal 5821, worth 184,000 RUB. No order referenced it. Deal 5823 had an order for 90,000 RUB against 100,000 RUB. Together the two open incidents account for 194,000 RUB in the demo.

**Check 5.** The source still returned two pages. The 1C simulator returned HTTP 503. After two retries the check stopped with `lookup_complete=false`. The two existing incidents stayed open with the same total. This check supplied no fresh evidence about either order.

The [acceptance test](../tools/verify_stack.py) checks the incident IDs, the reopen event, the match count and the retained total. The recorded JSON contains the check results and connector diagnostics. The [in-memory example](../backend/examples/first_check.py) has no incident history, so running `outage` alone there prints `UNKNOWN` without a carried balance.

## How the demo pairs records

| Question | Bitrix24 field | 1C demo field |
| --- | --- | --- |
| Does the order reference the deal? | `id` | `CRMDealID` |
| Which record is this? | `id` | `Ref_Key` |
| When did the deal enter its current stage and when was the order created? | `movedTime` | `Date` |
| When was each record edited? | `updatedTime` | `UpdatedAt` |
| Do amount and currency agree? | `opportunity`, `currencyId` | `Total`, `Currency` |
| Which customer does each side report? | `contactId` | `Customer` |

The [HTTP adapters](../backend/app/connectors/http.py) call [crm.item.list](https://apidocs.bitrix24.com/api-reference/crm/universal/crm-item-list.html) with `entityTypeId=2` and map `stageSemanticId=S` to `WON`. The [rule](../backend/app/rules.py) matches by the external deal reference. An order for the same customer alone cannot close a missing-order incident.

Try the [six-minute example](https://chidori31.github.io/chidori31/syncguard/deadlines/#delay-5-5821). For one matching order with the correct amount and currency, creation exactly at the deadline is on time. If the lookup is complete and there is still no order at that instant, the missing-order rule fires. Later edits do not move the start of the window.

## What a complete read establishes

- Bitrix24 pagination follows `next` and checks the final `total` against the unique rows returned. The [API limits results to readable items](https://apidocs.bitrix24.com/api-reference/crm/universal/crm-item-list.html). A matching count cannot establish visibility outside that scope.
- The demo reads the `Document_CustomerOrder` collection over [OData](https://1c-dn.com/blog/methods-of-integration-with-1c-enterprise-applications/). It follows collection page links and checks the advertised count. Repeated IDs or inconsistent counts invalidate the read. [Connector tests](../backend/tests/test_http_connectors.py) cover these cases.
- A complete paginated read cannot freeze both systems at one instant. Records can change during the check. The demo assumes that `Date` represents actual creation time. A different 1C configuration needs its own field mapping, time zone and reference rules.

The demo API uses simulators only. No live Bitrix24 or 1C installation was used to verify this contract.
