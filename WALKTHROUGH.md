# Evaluation walkthrough

## Demonstration order
1. Open /docs and seed two riders, a restaurant and customer with /api/eval/actors.
2. Create an order using an Idempotency-Key. Retry it and show the same ID.
3. Attempt ACCEPTED before paying (409). Sign the raw payment webhook; retry the same event to show no duplicate effect.
4. Set ACCEPTED then READY, poll the nearest rider's offers, and accept. Show that another rider cannot accept that offer.
5. Open the live SSE connection, set PICKED_UP, send a location ping closer to the dropoff, and observe the ETA adjust. Mark DELIVERED and show released capacity.
6. Call support/ask with the order ID and inspect the tool_calls result.
7. Show reports and CI; run python -m unittest discover -s tests -v.

## Interview answers
- A job is inserted in the same transaction as READY. The dispatch worker handles offers asynchronously. A crash cannot lose an already committed job.
- The race-safe invariant relies on one writer transaction acquiring a lock before reading assignment/capacity, unique pending/accepted offer indexes, conditional assignment, and atomic commit of the state plus event. Reservations count toward the rider's remaining capacity until expiry.
- Timeout is not just a timer: acceptance independently validates expires_at under the same database lock. A request arriving after expiry gets 409 even if the worker hasn't run cleanup.
- SQLite's R*Tree index narrows potential riders, exact Haversine determines nearest, latest-point upserts avoid a growing location history. A rider stale for >=60s cannot be assigned; assigned-order ETA becomes unavailable until the next ping.
- SSE is event-log polling with cursor replay. Durable state and event changes commit together, making the stream recoverable. Named events carry full snapshots.
- An AI model may route requests to a tool if OPENAI_API_KEY is available. Authenticated database tools return facts and deterministic responses prevent fabricated statuses. The local fallback router requires no external API or model.
- SQLite is a deliberate single-node choice for the assessment. At large multi-node production scale, use PostgreSQL transactional assignment, Redis GEO and streams/broker plus pub/sub; avoid pretending SQLite is a distributed database.
