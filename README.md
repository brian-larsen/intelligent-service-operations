# Intelligent Service Operations

Support teams need to know what a request concerns and how urgently to respond.
V1 records each request as a Ticket, then uses local rules to assign a Category
and Priority. It runs without API keys or a telemetry backend. There is no LLM,
assignment or authentication in V1. Use synthetic data on a local machine.

## Quickstart

Install Git and Docker with Compose v2. Start Docker, then run

```sh
git clone https://github.com/brian-larsen/intelligent-service-operations.git
cd intelligent-service-operations
docker compose up --build -d --wait
docker compose run --rm smoke-test
```

The smoke test prints a pending Ticket ID followed by `classified as billing, urgent`.
Run the last command again to create another Ticket. No seed data is required.
Open [Support Ticket](http://localhost:8000/) to enter a title, description and
optional suggestions. Matching rules can override your suggestions. The page
checks the saved Ticket every second and shows suggestions beside assigned
values. Refresh the same tab to recover the current Ticket.

After 30 seconds, **Check Status Again** resumes checking. **Retry Classification**
retries a failed Classification on the same Ticket. **Submit Another Ticket**
clears the form and forgets the ID in this tab. The saved Ticket stays in
PostgreSQL. If creation is unconfirmed, **Return to Form** lets you review
your inputs. Submitting again could create a duplicate.

Open [interactive API docs](http://localhost:8000/docs) to explore the API.
Stop with `docker compose down`. The named volume retains Tickets across starts.

### Acceptance run

At commit `4b98e87`, the first smoke test passed in 31 seconds from a clean
local Git clone on macOS arm64 with Colima and Docker Compose 5.7.0. A fresh
BuildKit builder pulled images and installed dependencies. The run used a new
volume and alternate host ports to avoid local conflicts. Timing excludes
GitHub transfer. A separate cached build took 8 seconds, and a second smoke
test on that volume classified a new Ticket. The manual walkthrough confirmed
the POST and worker logs shared a Ticket ID and had different trace IDs.

## Architecture

```mermaid
flowchart LR
    Client -->|POST or GET| API[FastAPI]
    API -->|commit pending or read| DB[(PostgreSQL)]
    DB -->|pending rows| Worker[Background thread]
    Worker --> Rules[Local Classification rules]
    API -->|manual Classification| Rules
    Rules -->|save result under row lock| DB
    API --> Logs[JSON stdout]
    Worker --> Logs
```

## Follow a Ticket

Check readiness and submit a request.

```sh
curl -i http://localhost:8000/health/ready
curl -i http://localhost:8000/tickets -H 'Content-Type: application/json' \
  -d '{"title":"Charged twice","description":"Affects all customers"}'
```

Expect HTTP 201 with `status` set to `pending` and null Category and Priority.
Replace 16 with the returned ID. Repeat the GET if still pending.

```sh
id=16
curl -i "http://localhost:8000/tickets/$id"
docker compose logs --no-log-prefix api | grep -E "\"ticket_id\": $id(,|})"
```

The stored Ticket should show `classified`, `billing` and `urgent`. Match the
POST's X-Trace-ID to its completion log. Look for the same ticket_id in the
worker decision with a different trace_id and sources `rule:charged twice`
and `rule:all customers`.

## REST contract

| Request | Success |
| --- | --- |
| GET /health/live | 200 while the process responds |
| GET /health/ready | 200 after a database query succeeds |
| POST /tickets | 201 with the committed pending Ticket |
| GET /tickets/{ticket_id} | 200 with the stored Ticket |
| POST /tickets/{ticket_id}/classify | 200 with the resulting Ticket |

Submit nonblank strings for `title` and `description`. Optional nullable strings
`category_hint` and `priority_hint` suggest values. Extra fields are rejected.
Responses include these four fields plus `id`, `created_at`, `status`, `category`
and `priority`. Matching phrases in either text take precedence over recognized
hints. Defaults are other and normal. See the ordered rules in [main.py](main.py).

Manual Classification retries a `classification_failed` Ticket and returns
stored successes without another decision. Append `?force=true` to reevaluate.
A failed reevaluation preserves the last successful values.

Every response includes X-Trace-ID. Errors replace the old detail envelope.
For example, an omitted title returns HTTP 422 with a matching trace ID.

```json
{"error":{"code":"VALIDATION_ERROR","message":"Invalid request","trace_id":"0123456789abcdef0123456789abcdef","details":[{"loc":["body","title"],"msg":"Field required","type":"missing"}]}}
```

| HTTP | Code | Meaning |
| --- | --- | --- |
| 404 | TICKET_NOT_FOUND | Unknown Ticket on read or Classification |
| 422 | VALIDATION_ERROR | Check details for field locations, messages and types |
| 500 | CLASSIFICATION_FAILED | Classification attempt failed |
| 500 | INTERNAL_ERROR | Other internal failure |
| 503 | DATABASE_UNAVAILABLE | Cannot access PostgreSQL |

## Observability and troubleshooting

Application logs are JSON on stdout. Filter `http.request.completed` by trace_id,
route, status_code or duration_ms. Follow `ticket.classification` by ticket_id
across restarts. Check trigger, sources, outcome and previous values for forced
attempts. Successful probes and empty polls are quiet. Avoid adding Ticket text,
request bodies, query strings, credentials or SQL parameters to telemetry.

To export OpenTelemetry spans over OTLP/HTTP, set `OTEL_EXPORTER_OTLP_ENDPOINT`
to a collector base URL reachable **from the API container** and run
`docker compose up -d --wait` again. The exporter appends `/v1/traces`.
Inspect HTTP, PostgreSQL, `ticket.create`, `ticket.process` and `ticket.classify`
spans. Unset the variable and recreate the API to disable export.

- If startup fails, inspect `docker compose ps` and `docker compose logs db api`.
  For port conflicts set `POSTGRES_PORT` or `API_PORT` before starting and adjust
  host commands accordingly. Container ports stay unchanged.
- If live works but ready returns 503, check database health and credentials.
  Compose uses the local password `local_dev_password`. Set `POSTGRES_PASSWORD`
  before first start to override it. Changing it later leaves the stored role unchanged.
- If a Ticket stays pending, check worker database errors. The worker resumes
  pending work on restart. Retry completed failures through the manual endpoint.
- Schema initialization runs only on a new volume. For older UUID volumes,
  back up first and run the one-time migration below. The separate optional
  seed script preserves existing rows and reserves IDs 1 through 15 for fixtures.

```sh
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U service_operations -d service_operations < db/migrate-ticket-ids-to-integer.sql
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U service_operations -d service_operations < db/seed.sql
```

## Native development and testing

Stop the Compose API first to free port 8000. With Python 3.12, run

```sh
docker compose up -d --wait db
python3 -m venv venv
. venv/bin/activate
python -m pip install -r requirements-dev.txt
export DATABASE_URL='postgresql://service_operations:local_dev_password@127.0.0.1:55432/service_operations'
python -m uvicorn main:app --no-access-log
```

Stop Uvicorn. Use a disposable local database where the role can create schemas.
Each integration test that needs PostgreSQL creates and drops an isolated schema.

```sh
export TEST_DATABASE_URL="$DATABASE_URL"
unset DATABASE_URL
python -m mypy main.py telemetry.py smoke.py tests
python -m pytest
```

### Browser tests

With the development environment activated and the Compose API running
from the build above, run

```sh
python -m playwright install chromium
export TICKET_URL=http://127.0.0.1:8000
python -m pytest tests/test_page.py
```

The browser tests create real Tickets in the Compose database. Use a disposable
instance. Set both `TICKET_URL` and `TEST_DATABASE_URL` to run the complete
suite with `python -m pytest`. Without `TICKET_URL`, browser tests are skipped.

## Roadmap

| Version | Features |
| --- | --- |
| V1 | Ticket ingestion, database, REST API and rule-based Classification |
| V2 | LLM Classification, structured outputs and automated summaries |
| V3 | RAG over documentation and runbooks |
| V4 | Tool calling against simulated enterprise systems |
| V5 | Human approval, evaluation suite and audit logging |
| V6 | Monitoring, CI/CD and production hardening |

## Architectural decisions

[ADR 0001](docs/adr/0001-use-postgresql-for-durable-classification.md) uses
the Ticket row as durable work and a shared row lock for manual and worker
Classification. ADR 0002 uses Ticket ID to correlate independent worker traces
without persisting trace context in PostgreSQL.
