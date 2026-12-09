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
