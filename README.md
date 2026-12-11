# intelligent-service-operations
AI-powered support ticket classification and assignment.

## Local PostgreSQL

Start PostgreSQL and load 15 synthetic tickets:

```sh
docker compose up -d --wait
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U service_operations -d service_operations < db/seed.sql
```

Compose creates the `service_operations` database and the `tickets` table when
it initializes the PostgreSQL volume. The seed script can run repeatedly. It
inserts any missing fixtures as pending tickets and preserves existing rows.
The named volume retains data across `docker compose down` and subsequent starts.
The seed script uses integer IDs 1 through 15. PostgreSQL generates IDs starting
at 16 for new tickets.

If you already initialized the volume with UUID ticket IDs, run this one-time
migration before rerunning the seed script:

```sh
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U service_operations -d service_operations < db/migrate-ticket-ids-to-integer.sql
```

Connect from the host at `127.0.0.1:5432` using `service_operations` as the
database and username and `local_dev_password` as the development password.
Set `POSTGRES_PORT` to override the host port and set `POSTGRES_PASSWORD` before
the first start to choose a different password.

Verify the load on a fresh database:

```sh
docker compose exec -T db psql -U service_operations -d service_operations -c 'SELECT status, count(*) FROM tickets GROUP BY status;'
```

The query should return 15 pending tickets.

## Ticket API

Start PostgreSQL, install the runtime dependencies, and run FastAPI:

```sh
python -m pip install -r requirements.txt
export DATABASE_URL='postgresql://service_operations:local_dev_password@127.0.0.1:5432/service_operations'
python -m uvicorn main:app
```

`POST /tickets` accepts nonblank `title` and `description` strings and optional
nullable `category_hint` and `priority_hint` strings. It returns the committed
pending Ticket with HTTP 201. The interactive API documentation is available
at `/docs`.

The worker picks up pending Tickets automatically, including rows already in
PostgreSQL at application startup. Use `GET /tickets/{id}` to poll for the stored
Category and Priority.

Use `POST /tickets/{id}/classify` to classify a pending Ticket immediately, retry
a failed Classification, or retrieve a stored successful result. Add
`?force=true` to reevaluate a classified Ticket. A failed reevaluation returns
HTTP 500 and preserves the previous values. Classification decisions appear in
the application logs.

## Tests

Install the development dependencies and set `TEST_DATABASE_URL` to a
disposable PostgreSQL database where the test role can create schemas. Tests
initialize and remove a separate schema per case using the repository schema.

```sh
python -m pip install -r requirements-dev.txt
python -m mypy main.py tests
python -m pytest
```
