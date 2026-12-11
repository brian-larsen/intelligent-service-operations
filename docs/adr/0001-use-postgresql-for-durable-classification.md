# Use PostgreSQL for durable ticket classification

Ticket creation returns as soon as PostgreSQL commits the ticket with `pending` status, and classification must resume after a restart. The ticket row doubles as the durable work record, so V1 can recover pending work without a separate queue. The background worker and the manual classification endpoint use the same row lock while evaluating short, local rules and save the category, priority, and `classified` status in one transaction.

## Consequences

If a process stops before the classification transaction commits, PostgreSQL rolls back the transaction and releases the lock. A ticket that was pending is then eligible for the worker again. A completed attempt that records `classification_failed` requires a manual retry. Once a ticket is classified, ordinary classification requests return its stored result. A request with `force=true` reevaluates the ticket under the same row lock. A successful reevaluation replaces both values atomically, and a failed reevaluation preserves the last successful classification.
