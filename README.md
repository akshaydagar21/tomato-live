# Tomato Live

A backend for payment-gated food orders, asynchronous rider dispatch, capacity-safe offers, and live delivery tracking. Built for the AI Open round-two dispatch challenge.

**Stack:** Python 3.12, FastAPI, SQLite (WAL + R*Tree spatial index), JWT, durable SQL job queue, server-sent events (SSE), and a grounded function-calling support service.

## Start in under a minute

### Docker (recommended)
```sh
docker compose up --build
```
The API is at `http://localhost:8000`, interactive OpenAPI at `/docs`, health check at `/health`. The Compose volume persists the SQLite database.

### Python (no Redis, external database, or AI key needed)
```sh
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env             # Windows: Copy-Item .env.example .env
# Edit JWT_SECRET to a long random value.
python -m uvicorn app.main:app --env-file .env --host 0.0.0.0 --port 8000
```
Run with **one service replica and one Uvicorn worker** for the supported evaluation deployment. All request handlers and the background consumer share one durable local database file. A stable JWT secret is needed across restarts.

## Architecture

```mermaid
flowchart LR
    C[Customer / Restaurant] --> A[FastAPI + JWT + validation]
    R[Rider location / accept] --> A
    P[Mock payment provider] --> A
    A --> D[(SQLite WAL)]
    D --> Q[Durable dispatch jobs]
    Q --> W[Async consumer]
    W --> G[R*Tree nearest-rider search]
    G --> D
    W --> O[Offer with 30s deadline]
    O --> R
    D --> E[Durable tracking events]
    E --> S[SSE gateway]
    S --> C
    A --> T[Grounded support tools]
    T --> D
```

- **Order API:** validates role, order ownership, transitions and idempotency key.
- **Dispatch worker:** consumes due jobs from `dispatch_jobs`; the READY request only enqueues, never selects a rider. Each offer reserves a slot, and the queue schedules its expiry.
- **Location service:** one R*Tree update and one actor row update per ping; indexed spatial rectangle search followed by Haversine ranking. Server receipt time determines online status. Riders without a ping for 60 seconds are excluded.
- **Tracking gateway:** reads committed per-order events from an indexed append-only event log. It sends a snapshot followed by named SSE events, supports reconnect using `Last-Event-ID`, and emits a one-time offline update. Location, status, assignment, and payment events are written in the same transaction as their change.
- **Payment service:** signature verification on raw body, event ID deduplication and exact integer-minor-unit amount checks.
- **Support tools:** only retrieve authorized data. A configurable model can select a tool, but answers are generated deterministically from the verified tool result.

## API contract

All protected endpoints expect `Authorization: Bearer <JWT>`. JSON request bodies are validated. Standard errors:

```json
{"error":{"code":"INVALID_TRANSITION","message":"Cannot transition PLACED to READY"}}
```

| Method | Endpoint | Role / semantics |
|---|---|---|
| POST | /api/eval/actors | Public only when ENABLE_EVAL_ACTORS=true; exact evaluator response |
| POST | /api/orders | Customer; requires Idempotency-Key |
| POST | /api/orders/{id}/status | Restaurant for ACCEPTED/READY; assigned rider for PICKED_UP/DELIVERED; admin override within legal state graph |
| POST | /api/riders/{id}/location | Same rider or admin |
| GET | /api/riders/{id}/offers | Same rider or admin; live offers only |
| POST | /api/riders/{id}/offers/{offerId}/accept | Same rider or admin; atomic and expiration checked |
| GET | /api/orders/{id} | Owning customer, restaurant, assigned rider or admin |
| GET | /api/orders/{id}/track | Same authorization; SSE |
| POST | /api/payments/webhook | HMAC signature; no JWT |
| POST | /api/support/ask | Authorized actor |
| GET | /api/ops/orders/{id}/delay | Admin; structured delay classification |
| GET | /api/riders/{id}/route | Same rider or admin; batch route and ETA |
| GET | /api/riders/{id} | Same rider/admin; online status and active load |
| POST | /api/auth/register | Create a customer with username/password/location |
| POST | /api/auth/login | Username/password login |
| POST | /api/auth/admin-token | Optional ADMIN_BOOTSTRAP_KEY via X-Admin-Key |
| POST | /api/admin/actors | Admin provisions a customer, restaurant, rider or admin |

### 1. Seed actors

```sh
curl -X POST http://localhost:8000/api/eval/actors \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":28.6139,"lng":77.2090},"rider_capacity":2}'
```

Response contains exactly the required actor arrays: riders with id, token and capacity; restaurants and customers with id and token. The evaluation seed initializes riders online near the supplied point; ordinary provisioned riders must send a ping.

### 2. Place an order
```sh
curl -X POST http://localhost:8000/api/orders \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H 'Idempotency-Key: checkout-001' \
  -H 'Content-Type: application/json' \
  -d '{"restaurant_id":"RESTAURANT_ID","items":[{"name":"Meal","quantity":1,"price":250}],"total":250,"delivery_location":{"lat":28.622,"lng":77.213}}'
```
Returns a direct order object (not a wrapper), including `id`, `status`, `total`, `paid`, `rider_id`, delivery and pickup coordinates, and ETA fields. Duplicate identical requests return 200 with the same order ID, not a duplicate order. A conflicting payload for the same customer's idempotency key returns 409. Explicit total or priced items are accepted. When pickup/delivery coordinates are omitted, the registered restaurant/customer locations are used.

### 3. Sign the mock payment

```python
import hashlib, hmac, json, time, httpx, uuid
order_id = "ORDER_ID"
raw = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded",
                  "data": {"order_id": order_id, "amount": 250}},
                  separators=(",", ":")).encode()
t = int(time.time())
signature = hmac.new(b"whsec_aiopen_r2_test",
                     str(t).encode() + b"." + raw, hashlib.sha256).hexdigest()
response = httpx.post("http://localhost:8000/api/payments/webhook",
                      content=raw, headers={"Content-Type": "application/json",
                      "X-Signature": f"t={t},v1={signature}"})
print(response.status_code, response.json())
```

Signature tolerance is 300 seconds; forged/old signatures yield 401. An identical signed event ID/body yields `{"received":true,"duplicate":true}` and no side effect (idempotent provider acknowledgment). Reusing an ID for a different body returns 409. Payment does not itself advance the order to ACCEPTED; the restaurant must do that after payment.

### 4. Advance the restaurant statuses

```sh
curl -X POST http://localhost:8000/api/orders/ORDER_ID/status \
  -H "Authorization: Bearer $RESTAURANT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"status":"ACCEPTED"}'

curl -X POST http://localhost:8000/api/orders/ORDER_ID/status \
  -H "Authorization: Bearer $RESTAURANT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"status":"READY"}'
```

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED: payment confirmed
    ACCEPTED --> READY
    READY --> PICKED_UP: rider accepted offer
    PICKED_UP --> DELIVERED
    PLACED --> CANCELLED
    ACCEPTED --> CANCELLED
    READY --> CANCELLED: restaurant/admin only
```

Customer cancellation is allowed from PLACED/ACCEPTED, restaurant/admin from PLACED/ACCEPTED/READY. No cancellation after pickup. Cancelled and delivered are terminal. An assigned rider cannot skip pickup; capacity releases on delivery or cancellation. Payment/refund processing for cancellations is outside the mock scope.

### 5. Ping, list offers, accept and deliver

```sh
curl -X POST http://localhost:8000/api/riders/RIDER_ID/location \
  -H "Authorization: Bearer $RIDER_TOKEN" \
  -H 'Content-Type: application/json' -d '{"lat":28.614,"lng":77.209}'

curl http://localhost:8000/api/riders/RIDER_ID/offers \
  -H "Authorization: Bearer $RIDER_TOKEN"

curl -X POST http://localhost:8000/api/riders/RIDER_ID/offers/OFFER_ID/accept \
  -H "Authorization: Bearer $RIDER_TOKEN"
```
Poll the offers endpoint, which returns `{"offers":[{"offer_id":"…","order_id":"…"}]}`.
The nearest eligible rider receives a 30-second offer within the configured radius (default 10 km). An expired offer is never accepted, even if its cleanup job has not yet run. A repeated accept of an already accepted offer by its owner is safe and idempotent.
After acceptance, the rider posts the order status `PICKED_UP`, then `DELIVERED`, using their token.

### 6. Live tracking (SSE)
```sh
curl -N http://localhost:8000/api/orders/ORDER_ID/track \
  -H "Authorization: Bearer $CUSTOMER_TOKEN"
```
The stream sends an initial `snapshot` followed by `status`, `assignment`, `location`, `payment`, `offer`, or `offline` events. Example event (illustrative):

```text
id: 42
event: location
data: {"type":"location","id":"ORDER_ID","status":"PICKED_UP","rider_location":{"lat":28.615,"lng":77.21,"online":true,"timestamp":1798000000},"eta_seconds":315,"eta_minutes":5.2,...}
```

The actual data is complete valid JSON, including order total and status. Event IDs support reconnect using `Last-Event-ID: 42`. A heartbeat comment every 10 seconds keeps idle connections alive. Browser EventSource may use `?token=JWT` if it cannot send an Authorization header; use TLS, avoid logging query tokens, and prefer authenticated streaming fetch where possible. All events are order-scoped and resume cursors are validated. ETA is a transparent estimate based on a 1.3x distance factor, 20 km/h urban speed, pickup service time and batched route, not a road traffic API. An unavailable/stale location yields null ETA instead of a fabricated estimate.

### 7. Grounded support
```sh
curl -X POST http://localhost:8000/api/support/ask \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"order_id":"ORDER_ID","question":"Why is my order late?"}'
```
Response includes `answer`, `status`, `eta_seconds`, `reason_code`, and the actual `tool_calls` result. The tools are `get_order_tracking` and `classify_order_delay`. The local intent router works without an API key; setting `OPENAI_API_KEY` enables optional OpenAI-compatible function selection with a constrained tool schema (configure OPENAI_MODEL and OPENAI_BASE_URL if needed). In either mode the application executes an authorized database-backed tool and renders the result using deterministic templates. Unknown causes are not invented. With no order ID, a customer can ask about their latest order; other roles must explicitly supply an authorized order ID. Ops reason codes include PAYMENT_PENDING, FOOD_PREPARATION, AWAITING_DISPATCH, AWAITING_RIDER_ACCEPTANCE, RIDER_LOCATION_STALE, and IN_TRANSIT. There is no inference of traffic or restaurant issues not evidenced by data.

## Concurrency walkthrough

**How do you prevent double assignment?**

SQLite WAL allows readers during writes; all dispatch and accept operations use `BEGIN IMMEDIATE`, acquiring the writer lock before examining availability. The transaction that creates a PENDING offer checks active assigned orders plus nonexpired reserved offers against rider capacity. SQLite partial unique indexes ensure at most one pending offer and at most one accepted offer per order. The acceptance transaction rechecks the offer/rider/order, checks actual active load, and uses `UPDATE orders ... WHERE rider_id IS NULL AND status='READY'` with a row count guard. The offer, assignment, queue deletion and tracking event commit together. All competing workers serialize at the critical section—even multiple processes sharing this local DB file.

**What happens on a late accept?**

The accept handler checks the authoritative wall clock *after* it acquires the writer lock. If the offer is expired or not pending, it rejects with 409 regardless of cleanup timing. The durable queue wakes at the offer deadline, expires it and tries the next nearest eligible untried rider. Once all available riders were tried, it retries least recently offered. If no rider has capacity or is nearby, the job remains queued and backs off for two seconds. A worker restart cannot lose a READY job, expiry or accepted assignment.

**How do location writes scale?**

Write only the latest coordinates, server timestamp and one spatial entry per rider, not an unbounded location history in the actor table. The R*Tree narrows the search to a bounding rectangle before the exact distance calculation. Active-order and offer indexes make capacity checks cheap; the offline cutoff is applied in the nearest-rider query. At 100 riders pinging every five seconds this is about 20 location writes/sec. Tracking events are durable for reconnect and retained per order; a production system should implement bounded retention. SQLite WAL is appropriate for the specified evaluation on a single local disk; for sustained multi-node production, use partitioned Redis GEO/current positions, PostgreSQL/PostGIS transactional assignments, a broker or transactional outbox, and distributed pub/sub for SSE fanout. Never put a SQLite file on a shared network filesystem for concurrent multi-machine writers.

## Extra features

- **Capacity-two batching and route planning:** dispatch respects capacity reservations without requiring one rider per order. `GET /api/riders/{id}/route` combines assigned pickups and deliveries, chooses the shortest valid sequence for up to two orders by checking pickup-before-dropoff permutations, and uses a greedy fallback for larger configured capacities. ETA follows that route. It is a coordinate-based plan, not commercial road routing. The dispatch policy remains nearest eligible rider.
- **Rate limiting:** per-actor token buckets protect order creation, pings and support calls (defaults 600, 180 and 30 per minute); configurable via ORDER_RATE_LIMIT, LOCATION_RATE_LIMIT and SUPPORT_RATE_LIMIT. Single-process scope; replace with distributed rate limiting if horizontally scaled.

## Automated tests and simulator

```sh
pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python scripts/simulate.py --url http://localhost:8000 --orders 200 --riders 100
python scripts/simulate.py --url http://localhost:8000 --orders 300 --riders 100 --timeout 120
```

The simulator exercises the actual HTTP API, creates and pays orders, advances restaurant statuses, moves 100 riders every five seconds, accepts offers, picks up and delivers orders. It checks unique rider assignment and observed capacity; it reports ready-to-accept latency and completed deliveries. Use a fresh evaluation DB for a clean benchmark. The included reports are genuine local execution results, not estimates or deployment claims:
- `reports/integration-tests.txt`
- `reports/simulator-300-orders.json`

Tests cover concurrent idempotency, competing dispatch and accepts, expired offers, capacity, offline exclusion, payment forgery/duplicate/replay conflicts, legal states and authorization, grounded support, real TCP SSE (including resume), routing, and rate limiting. GitHub Actions CI is configured to run the tests on pushes.

## Deployment and evaluation submission

1. Create a **new PUBLIC GitHub repository** after the challenge brief unlocks. Push this project to it (do not commit .env, database files or real credentials).
2. Deploy one service on a persistent-volume Linux host (Docker or Python). `render.yaml`, `railway.toml` and the Dockerfile are included as deployment templates. Use a mounted disk at `/data` with `DB_PATH=/data/tomato.sqlite` for persistence across restarts; set a stable strong JWT_SECRET. Railway/Docker may require volume ownership/setup depending on the platform. Render's free blueprint is for evaluation convenience; its local storage may be ephemeral and the service may sleep, so prefer a persistent, always-on deployment for evaluation.
3. Set evaluation variables:
   - `ENABLE_EVAL_ACTORS=true`
   - `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`
   - `JWT_SECRET=<random long secret>`
   - `DB_PATH=<writable SQLite filepath>`
   - `PORT=<provider port>` if not automatically set.
4. Verify `https://YOUR_URL/health` and `https://YOUR_URL/docs`. Run the simulator against the public URL before submission; a cold start or a restricted ingress may affect timing. Submit the actual repository and deployment URLs in the contest portal.

For GitHub CLI (once authenticated locally):
```sh
git init -b main
git add .
git commit -m "Implement Tomato Live order dispatch and tracking backend"
gh auth login
gh repo create tomato-live --public --source=. --remote=origin --push
```

**Production safeguards:** disable the unauthenticated evaluator seeding hook after evaluation; replace the known test webhook secret; retain TLS and strong secrets; add payment-provider reconciliation/refunds, metric dashboards, proper road ETA, event retention and load tests using production hardware. The default dev-generated JWT secret changes on restart unless configured. The local benchmark does not guarantee 50,000 production orders/day or throughput on every hosting tier.

## Source map

| Module | Responsibility |
|---|---|
| app/main.py | FastAPI routes, auth, validation, SSE |
| app/service.py | Order state machine, creation, location, dispatch and accept transactions |
| app/dispatch.py | Background queue worker, offline notification |
| app/db.py | Schema, transactions, unique indexes, R*Tree |
| app/geo.py | Spatial search and Haversine distances |
| app/payments.py | HMAC verification and idempotent payment |
| app/support.py | Authorized tracking and delay tools |
| app/routing.py | Batch route planner |
| app/limits.py | Token bucket rate limiter |
| tests/ | Automated tests |
| scripts/simulate.py | Real HTTP simulator |

The final local run completed 300 orders with 100 riders in 56.512 seconds, median ready-to-accept 2.977 seconds, p95 6.411 seconds, 972 location pings, max rider load 2, zero double assignments and zero capacity violations. The post-run database integrity and assignment audit is in `reports/database-verification.json`. An earlier load run completed before the bonus additions; an intermediate final run hit a transient HTTP disconnect, so the simulator now retries safe requests, and the final result is from the successful rerun. These are local benchmark results, not hosted results.

## Submission checklist and feature status

The separate [ARCHITECTURE.md](ARCHITECTURE.md) contains architecture and sequence diagrams, the data model, concurrency invariants, and trade-offs.

| Feature | Status |
|---|---|
| JWT authorization, input validation, consistent errors | Implemented and tested locally |
| Order transitions and idempotency | Implemented and tested locally |
| Location index and offline detection | Implemented and tested locally |
| Asynchronous dispatch, expiration and capacity constraints | Implemented and stress-tested locally |
| SSE tracking, ETA and cursor replay | Implemented and tested over real local HTTP |
| Signed payment webhook and event deduplication | Implemented and tested locally |
| Grounded support and delay classification | Implemented and tested locally; optional external model not verified |
| Simulator, integration tests, batch route planning and rate limits | Implemented and tested locally |
| Cloud deployment | Health, Swagger and evaluator actor creation verified on Render; full hosted benchmark pending |

### Evaluator test access

Enable `ENABLE_EVAL_ACTORS=true` and use the documented `POST /api/eval/actors` hook to generate fresh customer, restaurant and rider IDs and signed JWT test tokens. No preconfigured password or private credentials are required. The mock payment provider uses the challenge's prescribed test webhook secret. Do not commit production credentials or real tokens.

### Development assistance log

- ChatGPT was used to generate the backend implementation, architecture, integration tests, simulator, deployment configuration and documentation based on the supplied challenge brief.
- The local tests and HTTP simulator were executed during development; results are recorded in `reports/`. A transient simulator disconnect was addressed with retries of safe requests and the complete load run was repeated successfully.
- The candidate configured and deployed the GitHub repository to Render. The live service health, API documentation and evaluator actor creation were verified.
- The hosted load benchmark and optional external LLM integration remain unverified. The candidate should review the implementation and independently verify the behavior before making the submission attestation.
