# RabbitMQ wake-ups for the intake queue

Status: accepted for the isolated lab.

PostgreSQL owns intake delivery, ordering, retries, receipts, and replay. A
RabbitMQ message wakes the existing PostgreSQL worker so an external notification
does not become a second source of delivery state. RabbitMQ fits this queue of
disposable notifications. A Kafka log would add independent retention and
consumer offsets without replacing the PostgreSQL replay and ordering rules.

The intake transaction inserts the event, delivery and outbox row together.
A relay claims one unsent row with `FOR UPDATE SKIP LOCKED`, sends a persistent
message to a durable queue and records publication after the broker confirms it.
If the relay loses its database commit after confirmation, it can send the same
hint again. The consumer acknowledges after the PostgreSQL transaction commits.
Losing that acknowledgement can redeliver the hint. The PostgreSQL worker still
applies its normal claim, freshness and receipt rules.

The lab uses a single-node broker and one-shot commands. Schedule the PostgreSQL
worker independently in a deployment so events deferred until a future time,
events submitted before the migration and events received during broker outages
can all progress. Monitor unpublished outbox rows and PostgreSQL queue age.
Broker replication, outbox retention and continuous relay deployment require
separate decisions.

## Run locally

Apply the backend Alembic migrations against a disposable PostgreSQL instance.
From the repository root, set `SYNCGUARD_RABBITMQ_LAB_PASSWORD` in the shell and run:

```powershell
docker compose -p syncguard-middle-broker -f compose.rabbitmq.lab.yaml up -d --wait
```

If the dedicated lab container exits with `eacces` for `.erlang.cookie`,
verify the mounted volume in `docker inspect syncguard-middle-broker-rabbitmq-1`.
In this lab a root-owned cookie in that volume was repaired by assigning it to
`rabbitmq:rabbitmq` and setting mode `600` from a temporary root container
mounting the same volume. Then rerun Compose. Keep the cookie contents private.

In the backend directory, with the backend environment active, set
`DATABASE_URL` to the lab database and `RABBITMQ_URL` to the dedicated
broker (`amqp://lab:<url-encoded-password>@127.0.0.1:55672/%2F`). After
submitting an intake event, run:

```powershell
python -m app.broker_worker publish
python -m app.broker_worker work
```

Run the integration tests from the repository root with `TEST_DATABASE_URL`
and `RABBITMQ_TEST_URL` pointing to the disposable services. Setting
`RUN_RABBITMQ_RESTART=1` also stops and starts the dedicated Compose broker.

```powershell
python -m pytest -q backend/tests/test_intake_broker.py
```

See the [RabbitMQ acknowledgement and publisher-confirm documentation](https://www.rabbitmq.com/docs/confirms)
for the two independent acknowledgement paths.
