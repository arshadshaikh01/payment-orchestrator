# Mini Payment Orchestrator

A backend payment orchestration service and React checkout UI that routes mock payments across **UPI**, **Card**, and **Wallet** through multiple simulated bank gateways with **database-enforced idempotency**, an **atomic payment state machine**, **smart rolling-success-rate routing**, **circuit breakers**, and **pre-authorization risk checks**.

---

## Problem Statement

Modern payment systems sit in front of multiple payment methods and bank/PSP gateways that experience transient timeouts, partial outages, and duplicate client retries. A payment orchestrator must:

1. Expose **one unified API** across heterogeneous payment methods (UPI, Card, Wallet).
2. Guarantee **at-most-once charging** under network retries and concurrent duplicate requests.
3. Enforce **strict payment lifecycle transitions** so concurrent workers can never corrupt payment state.
4. Detect degraded gateways and **fail over automatically** without cascading failures.
5. Reject obvious velocity/high-amount abuse **before** incurring downstream gateway calls.

---

## Architecture

```mermaid
flowchart LR
    UI["React Checkout (Vite)"] -->|"POST /v1/payments + Idempotency-Key"| API["FastAPI API Layer"]
    API -->|"1. Validate payload"| Adapters["PaymentMethodAdapter (UPI / Card / Wallet)"]
    API -->|"2. INSERT ... ON CONFLICT DO NOTHING"| DB[("PostgreSQL (payments, attempts, events)")]
    API -->|"3. Pre-auth score()"| Risk["Risk Engine (RuleBasedRiskScorer)"]
    Risk -->|REJECT| SM["State Machine (transition)"]
    Risk -->|ALLOW| SM
    SM -->|"CREATED -> PROCESSING"| Router["Smart Router + Circuit Breaker"]
    Router -->|"Rank by 5m rolling rate"| GW1["Mock Gateway A (90-92%)"]
    Router -->|"Retryable fallback"| GW2["Mock Gateway B (96-98%)"]
    Router -->|"Record PaymentAttempt"| DB
    GW1 -->|"Result"| SM
    GW2 -->|"Result"| SM
    SM -->|"PROCESSING -> SUCCESS / FAILED"| DB
```

---

## Payment State Machine

Every status change passes through a single function, `app.domain.state_machine.transition()`, which validates transitions against an immutable transition table and executes an atomic conditional SQL update (`UPDATE payments SET status = :new WHERE id = :id AND status = :expected`), logging each change in `payment_events` inside the same transaction.

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> PROCESSING : transition() [Risk ALLOW]
    CREATED --> FAILED : transition() [Risk REJECTED]
    PROCESSING --> SUCCESS : transition() [Gateway succeeded]
    PROCESSING --> FAILED : transition() [Non-retryable / retries exhausted / reconcile]
    SUCCESS --> [*]
    FAILED --> [*]
```

---

## How Key Reliability Features Work

### 1. Concurrency-Safe Idempotency (`app/domain/idempotency.py`)
- Requests require `X-Merchant-Id` and `Idempotency-Key`.
- A canonical SHA-256 `request_hash` is computed over the request body (in memory; full card numbers and CVVs are never persisted).
- Concurrency is enforced by PostgreSQL's `UNIQUE (merchant_id, idempotency_key)` constraint via `INSERT ... ON CONFLICT DO NOTHING RETURNING id`—no Python or Redis locks are used.
  - **Same key + same body (completed)**: returns HTTP `200` with the original stored payment without touching risk or gateways.
  - **Same key + same body (still `PROCESSING`)**: returns HTTP `409` (`REQUEST_IN_PROGRESS`) with the `payment_id`.
  - **Same key + different body**: returns HTTP `422` (`IDEMPOTENCY_PAYLOAD_MISMATCH`).
- **Crash recovery**: `reconcile_stuck_payments()` scans `PROCESSING` rows older than `RECONCILE_STUCK_MINUTES` and resolves them via `transition()` based on recorded attempts (in production, by polling the gateway status API before finalizing).

### 2. Unified Method Adapters (`app/gateways/`)
- `PaymentMethodAdapter` defines `validate()`, `extract_safe_metadata()`, and `charge()`.
- **UPI**: regex VPA validation (`name@handle`).
- **Card**: Luhn checksum + expiry validation + CVV check; persists only `last4` and `brand`.
- **Wallet**: format and simulated balance validation.
- Adding a new payment method (e.g., Netbanking) requires only a new adapter class registered in `ADAPTERS` with zero changes to the API layer.

### 3. Smart Routing, Retries, & Circuit Breaker (`app/domain/routing.py`)
- **Pure ranking**: `rank_gateways()` ranks eligible gateways by 5-minute rolling success rate from `payment_attempts`, using Bayesian prior smoothing (`prior_weight=20, prior_rate=0.90`) so idle/new gateways still receive traffic.
- **Retry & Fallback**: retries **only** `retryable` errors (`TIMEOUT`, `BANK_DOWN`, `NETWORK_ERROR`) up to 3 total attempts with exponential backoff; never retries non-retryable declines (`INSUFFICIENT_FUNDS`, `INVALID_ACCOUNT`, `DO_NOT_HONOR`).
- **Circuit Breaker**: tracks the last 20 attempts per gateway. Once a gateway has at least 10 samples with success rate `< 50%`, it transitions `CLOSED -> OPEN` for 30 seconds, skipping it completely; after 30s it enters `HALF_OPEN` for a single probe request, closing on success or re-opening on failure.

### 4. Pre-Authorization Risk Check (`app/domain/risk.py`)
- Evaluates `score(payment, session)` before any gateway call using explainable rules:
  - **Velocity**: `>= 5` prior payments from the same `customer_ref` in 10 minutes (+60 score).
  - **Amount threshold**: `amount_minor > 5,000,000` (₹50,000) (+55 score).
  - **Repeated failures**: `>= 3` failed payments in 10 minutes (+55 score).
  - **Spend anomaly**: `>= 5x` (+35) or `>= 10x` (+55) above customer's historical average.
- Score `>= 50` transitions `CREATED -> FAILED` (`failure_code = "RISK_REJECTED"`) with zero gateway calls.

---

## How to Run

### Prerequisites
- Python 3.11+
- Node.js 20+
- PostgreSQL 15+ (via `docker compose up -d` or local PostgreSQL)

### 1. Database & Environment
```bash
# Option A: Docker Compose
docker compose up -d

# Option B: Local PostgreSQL (create databases `payment_orchestrator` and `payment_orchestrator_test`)
cp backend/.env.example backend/.env
# Edit backend/.env with your DATABASE_URL and TEST_DATABASE_URL
```

### 2. Backend Setup & Migrations
```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```
Verify health:
```bash
curl http://localhost:8000/health
# {"status":"ok","db":"ok"}
```

### 3. Frontend Checkout UI
```bash
cd frontend
npm install
npm run dev
# Opens on http://localhost:5173
```

---

## Running Tests

```bash
cd backend
pytest -v
```
Verified test coverage (36 tests):
- **State Machine** (`tests/test_state_machine.py`): all 4 legal transitions, all 10 illegal transitions, and a 20-thread concurrency test confirming exactly 1 winner.
- **Adapters & Mock Gateways** (`tests/test_gateways.py`): VPA, Luhn/expiry/CVV, wallet balance, `success_rate=1.0`/`0.0`, and runtime `/admin/gateways/{name}` updates.
- **Payments API** (`tests/test_payments_api.py`): happy path + `payment_events` audit rows, card PAN/CVV non-persistence, header/payload validation errors, gateway failure persistence.
- **Idempotency** (`tests/test_idempotency.py`): sequential replay, 422 payload mismatch, **50 concurrent threads hitting the same key (1 DB row, 1 gateway charge)** verified across 10 consecutive runs, and `reconcile_stuck_payments()`.
- **Routing & Circuit Breaker** (`tests/test_routing.py`): retryable fallback, non-retryable no-retry, `CLOSED -> OPEN -> HALF_OPEN -> CLOSED` lifecycle, and `/v1/gateways/health`.
- **Risk Engine** (`tests/test_risk.py`): pure rules, 6th rapid payment rejected pre-auth without calling gateway, repeated-failure rejection.

---

## Load Test Results (Locust)

All benchmarks below were measured on a single local machine with **simulated mock gateways** (`10–40 ms` simulated bank latency) and **90% new payments + 10% duplicate idempotency-key replays**.

- **Machine Specs**: AMD Ryzen 3 3300U (4 cores / 4 threads), ~3.4 GB usable RAM, Windows, PostgreSQL 18 (`max_connections = 100`), `uvicorn app.main:app --workers 4`.

### Throughput & Latency (`uvicorn --workers 4`, 2 minutes per run)

| Concurrency | Requests (2m) | Req/s (RPS) | HTTP Failures | p50 (ms) | p95 (ms) | p99 (ms) | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 10 users | 4,353 | 36.85 | 0 (0.00%) | 110 | 200 | 280 | Duplicate replays p95: 94 ms |
| 50 users | 5,682 | 47.67 | 0 (0.00%) | 840 | 1,800 | 5,200 | Duplicate replays p95: 230 ms |
| 100 users *(before fix)* | 3,995 | 33.48 | 12 (0.30%) | 1,700 | 6,900 | 33,000 | Hit SQLAlchemy `QueuePool` timeouts |
| **100 users *(after fix)*** | **6,274** | **53.24** | **0 (0.00%)** | **1,300** | **3,600** | **8,100** | **+59% RPS, -48% p95, 0 errors** |

### Bottleneck Found & Fixed (Before vs After at 100 Users)
- **Root Cause**: In `execute_routed_charge()`, calling `session.rollback()` after the read-only `fetch_gateway_window_stats()` query expired the `payment` ORM instance. Inside the subsequent gateway retry loop, reading `payment.id` triggered an implicit SQLAlchemy `_load_expired` reload query and **held a PostgreSQL pool connection checked out across the simulated gateway `time.sleep()` and retry backoffs**, exhausting `QueuePool(15, overflow=5)` under 100 concurrent users (`sqlalchemy.exc.TimeoutError`).
- **Fix**: Captured `payment_id = payment.id` up front, replaced `session.rollback()` with `session.commit()` (honoring `expire_on_commit=False` to immediately return the connection to the pool without expiring `payment`), and batch-inserted `PaymentAttempt` rows only after all gateway I/O finished. Result: **0% errors**, **+59% RPS (33.48 → 53.24)**, **-48% p95 (6,900 ms → 3,600 ms)**, and **-75% p99 (33,000 ms → 8,100 ms)**.

### Gateway Outage Failover Impact (50 users, 60s, 1 worker)

| Scenario | Req/s | HTTP Error % | p50 (ms) | p95 (ms) | UPI Payment Success Rate | Gateway Behavior |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| All gateways healthy | 27.88 | 0.00% | 1,500 | 2,700 | 99.80% (487/488) | Traffic shared across `upi_gw_a` & `upi_gw_b` |
| `upi_gw_a` killed (`0%`, `BANK_DOWN`) | 27.62 | 0.00% | 1,500 | 2,700 | 98.53% (535/543) | `upi_gw_a` tripped to `OPEN` after 11 fails; 554 attempts routed to `upi_gw_b` |

---

## Limitations & Future Work

- **Mock gateways**: Gateways are in-process simulators (`mock_bank.py`), so runtime `/admin/gateways/{name}` overrides and in-memory circuit breakers are per-worker process rather than shared across workers (in production, gateway health and breaker state live in Redis or a shared control plane).
- **No auth, refunds, or webhooks**: Intentionally omitted to keep focus on core orchestration reliability.
- **Sync FastAPI handlers**: Converting DB access and downstream HTTP calls to `async`/`httpx` + PgBouncer would further increase concurrency per worker on I/O-bound workloads.
- **Single-node PostgreSQL**: Production scale (10x+) would add read replicas for analytics/risk queries, time-partitioned `payment_attempts`, and an outbox/worker queue for async processing and reconciliation.
