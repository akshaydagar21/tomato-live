# Tomato Live — Architecture

## Architecture diagram

```mermaid
flowchart LR
    CU[Customer] --> API[FastAPI REST API / JWT]
    RE[Restaurant] --> API
    RI[Rider] --> API
    PP[Mock payment provider] --> API
    API --> DB[(SQLite WAL)]
    DB --> Q[Durable dispatch jobs]
    Q --> W[Async dispatch worker]
    W --> G[R*Tree spatial index]
    G --> W
    W --> DB
    RI -->|Offer acceptance| API
    DB --> EV[Order event log]
    EV --> SSE[SSE gateway]
    SSE --> CU
    API --> SU[Support tool dispatcher]
    SU --> DB
```

One FastAPI deployable serves the endpoints and starts an asynchronous dispatch consumer in its lifespan. HTTP requests only enqueue dispatch jobs when an order becomes READY. The worker selects nearby riders, creates time-bound offers, and reschedules missed offers. SQLite WAL supports concurrent readers while serializing write transactions. The location index uses SQLite R*Tree bounding-box lookup followed by exact Haversine ranking.

## Data model

```mermaid
erDiagram
    ACTORS ||--o{ ORDERS : "customer / restaurant / rider"
    ACTORS ||--o{ OFFERS : receives
    ORDERS ||--o{ OFFERS : has
    ORDERS ||--o| DISPATCH_JOBS : queues
    ORDERS ||--o{ PAYMENT_EVENTS : receives
    ORDERS ||--o{ TRACKING_EVENTS : emits
    ACTORS ||--o| RIDER_GEO : "indexed by seq"
```

| Entity | Key fields and constraints |
|---|---|
| actors | id (unique), seq (PK), role, username, password_hash, lat/lng, capacity, last_seen, offline_notified |
| rider_geo | seq, min/max latitude, min/max longitude; R*Tree latest-position index |
| orders | id (PK), customer_id, restaurant_id, rider_id, status, total_cents, paid, pickup and delivery coordinates, timestamps, request_hash; unique (customer_id, idempotency_key) |
| offers | id (PK), order_id, rider_id, status, created_at, expires_at; partial unique indexes for one pending offer and one accepted offer per order |
| dispatch_jobs | order_id (PK), due_at (indexed), attempts |
| payment_events | id (PK), order_id, body_hash, received_at |
| tracking_events | seq (PK), order_id, event_type, payload, created_at; index on (order_id, seq) |

## Dispatch and acceptance sequence

```mermaid
sequenceDiagram
    participant T as Restaurant
    participant API as Order API
    participant DB as SQLite
    participant W as Dispatch worker
    participant R as Rider
    T->>API: status READY
    API->>DB: Atomic status update + enqueue
    API-->>T: Return order
    W->>DB: Claim due job in write transaction
    W->>DB: Query online nearest riders, check capacity
    W->>DB: Insert pending offer, schedule expiry
    R->>API: Accept offer
    API->>DB: Lock, recheck deadline, state and capacity
    DB-->>API: Commit assignment + event + remove job
    API-->>R: Assigned order
    R->>API: PICKED_UP / location pings / DELIVERED
    API->>DB: Persist state and tracking events
```

### Invariants and failure recovery

- Order status changes follow the legal state graph; payment must be verified before ACCEPTED. The customer cannot skip states or operate another user's order.
- Dispatch reserves capacity using active orders plus unexpired pending offers. The worker and acceptance path acquire an immediate writer transaction before computing capacity. Conditional assignment and unique indexes prevent duplicate acceptance. Reservation is released by expiry or cancellation; active capacity is released on delivery or cancellation.
- Offer acceptance checks the deadline after taking the write lock. Late or unavailable offers are rejected even if the expiry consumer has not run.
- READY and its queue job are committed together. Restarting the process with the same database file preserves due jobs. Failed dispatch attempts remain queued for retry.
- Rider location is updated in a single transaction with the spatial index. Server receipt time determines eligibility; riders silent for at least 60 seconds are offline.
- Every tracking event is committed with the change it describes. SSE clients receive the initial snapshot, named changes, heartbeat messages and Last-Event-ID replay.
- Payment signatures are verified over the timestamp and original raw body. The event ID and body hash prevent duplicate side effects or conflicting replays; the integer minor-unit amount must match the order.
- Support uses authorized database tools to return current status, ETA and delay classification. The response is constructed from tool results rather than guessed facts; an optional LLM can select the tool, with a local intent router as fallback.

## Engineering trade-offs

| Decision | Benefit | Limitation / next step |
|---|---|---|
| SQLite WAL + R*Tree | Single deployment, indexed spatial reads, transactional constraints, no external infrastructure | One writer and local disk; for multi-node production use PostgreSQL/PostGIS for assignments and Redis for high-frequency locations |
| Durable SQL dispatch queue | READY/job atomicity, retry after restart, simple concurrency semantics | Poll interval and shared writer contention; migrate to a durable broker/outbox when scaling |
| SSE + event log | Lightweight live updates, order-scoped cursor replay | Event log needs retention; horizontal gateways require distributed pub/sub |
| Haversine and capacity-two route planning | Predictable ETA, pickup-before-delivery precedence, no routing service dependency | Distance and average speed are approximations; integrate traffic-aware routing |
| Local support tool router with optional model | No API key required for core testability; no invented status | Optional external model selection has not been verified in deployment |
| Render Free deployment | No paid infrastructure for a short evaluation | Cold starts and ephemeral disk; persistence through restarts and continuous availability are not guaranteed. A durable volume and always-on service are recommended before production |
| Per-actor local token buckets | Simple request protection | Not globally coordinated across replicas; move to a shared rate limiter |

## Validation evidence

The local final run completed 300 orders with 100 riders in 56.512 seconds, with zero double assignments or capacity violations. Thirteen tests passed, including real TCP SSE replay, dispatch races, payment replay and route planning. Database integrity and assignment audits passed. Actual reports are in `reports/`.

The deployed health endpoint, Swagger UI and evaluator actor hook were verified; the full load benchmark has not yet been verified on Render.
