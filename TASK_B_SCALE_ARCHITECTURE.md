# Page Pulse at Scale — Task B

**Target load:** 10,000 audits/day (~0.12 req/sec average), with bursts of
500 concurrent requests, and a customer-facing SLA on response time.

This document explains how Page Pulse (Task A) evolves from a single
process into a system that holds up under that load, without over-building
for traffic it doesn't actually have. 10k/day is not "big data" — the
design below is sized for the *burst*, not the average, because the
average is trivial.

---

## 1. Architecture

### The core problem this design solves

Task A's version has two properties that stop working the moment you run
more than one instance of it:

1. **In-memory cache and rate limiter** — each instance has its own copy,
   so a client hammering instance A isn't rate-limited on instance B, and
   a cache hit on A is a cache miss on B.
2. **Synchronous request handling** — the API thread that accepts a
   request also fetches the target page. If the target site is slow, that
   thread (and its share of capacity) is blocked for the full timeout
   duration. At 500 concurrent requests, if even 10% hit slow sites, you
   can exhaust your capacity fast.

The scaled design fixes both: shared state moves out of the process, and
slow work moves out of the request path.

### Components

| Component | Role |
|---|---|
| **Load balancer** | Distributes incoming requests across API instances; TLS termination; health checks |
| **API tier** (stateless, autoscaled) | Validates input, checks rate limit, checks cache, enqueues audit jobs, returns job status |
| **Redis** (managed, e.g. ElastiCache/Upstash) | Shared cache (audit results, TTL-based) + shared rate-limit counters, visible to every API instance |
| **Job queue** (managed, e.g. SQS) | Holds pending audit jobs; absorbs bursts; decouples ingestion from execution |
| **Worker tier** (stateless, autoscaled independently of API tier) | Pulls jobs off the queue, performs the actual page fetch + parse, writes results to Postgres and Redis |
| **Postgres** | Durable audit history — one row per completed audit, queryable, used for reporting |
| **Observability stack** (e.g. CloudWatch/Grafana + an alerting layer) | Metrics, logs, alerts (detailed in §4) |

### Data flow

1. Client sends `POST /audit`. API instance checks the rate limiter in
   Redis (shared across all instances — this is the fix for the
   single-process problem in Task A).
2. API checks Redis cache for a recent result for that URL. **Cache hit →
   return immediately (this is the fast path and covers most of the
   traffic, since audits are commonly re-run on the same handful of
   URLs).**
3. **Cache miss** → API pushes a job onto the queue and immediately
   returns `202 Accepted` with a `job_id`, instead of blocking the request
   thread on the page fetch. This is the key architectural change from
   Task A: **the API tier never waits on an external website.**
4. A worker pulls the job, fetches and audits the target page (same logic
   as Task A's `audit.py`, unchanged), writes the result to Postgres and
   Redis (so subsequent identical requests hit cache), and marks the job
   done.
5. Client polls `GET /audit/{job_id}` (or the API supports an optional
   webhook callback) until status is `complete`, then gets the same result
   shape as Task A returns today.

### Where state lives

- **Ephemeral, shared, fast-expiring** (cache entries, rate-limit windows) → Redis
- **Durable, queryable** (audit history) → Postgres
- **In-flight work** (jobs not yet processed) → the queue
- **Nothing meaningful lives on any individual API or worker instance** —
  this is what makes both tiers safely autoscalable and disposable.

### Diagram

```mermaid
flowchart LR
    Client -->|POST /audit| LB[Load Balancer]
    LB --> API1[API instance]
    LB --> API2[API instance]
    LB --> API3[API instance ...]

    API1 <--> Redis[(Redis<br/>cache + rate limits)]
    API2 <--> Redis
    API3 <--> Redis

    API1 -->|enqueue job| Queue[[Job Queue]]
    API2 -->|enqueue job| Queue
    API3 -->|enqueue job| Queue

    Queue --> W1[Worker]
    Queue --> W2[Worker]
    Queue --> W3[Worker ...]

    W1 -->|fetch + audit| Target[(Target Website)]
    W2 -->|fetch + audit| Target
    W3 -->|fetch + audit| Target

    W1 --> PG[(Postgres<br/>audit history)]
    W1 --> Redis
    W2 --> PG
    W2 --> Redis

    Client -.->|GET /audit/job_id| LB
```

### Handling the 500-concurrent burst specifically

- The API tier's job on a burst is cheap and fast (validate, check Redis,
  enqueue) — this can be horizontally scaled in seconds and comfortably
  absorbs 500 concurrent connections since none of them block on an
  external fetch.
- The **queue is the shock absorber**. It can accept 500 jobs instantly
  even if only 20 workers are running; the SLA is met on the *acceptance*
  side (`202` returned fast), and worker autoscaling catches up on the
  *processing* side within seconds.
- Worker count autoscales on **queue depth**, not CPU — CPU looks idle
  while workers wait on slow upstream sites, so CPU-based autoscaling
  would under-react to exactly the situation that matters.

---

## 2. Technology decision record

| Decision | Chosen | Rejected alternative | Why |
|---|---|---|---|
| Shared cache/rate-limit store | **Redis** (managed) | Keep in-memory per-instance | In-memory doesn't work once there's more than one instance — this is the whole reason Redis is needed, not a preference |
| Job queue | **Managed queue (e.g. AWS SQS)** | Kafka | Kafka's throughput and ordering guarantees solve problems this workload doesn't have (10k/day is ~0.12 req/sec average); it adds operational overhead — partitions, consumer groups, broker management — for no benefit here. SQS is simpler, cheaper, and has a built-in dead-letter queue for failed jobs. |
| Job queue | **Managed queue (SQS)** | Redis Streams / a hand-rolled in-memory queue | A hand-rolled queue loses every pending job on a restart or deploy — unacceptable once jobs represent real client requests, not just cache entries. Redis Streams is workable but means Redis becomes both the cache *and* the durability layer for in-flight work, which couples two concerns that should scale and fail independently. |
| Audit history storage | **Postgres** | DynamoDB / MongoDB | The data is uniformly structured (one audit = one row, fixed schema) and the main future use case is reporting/aggregation ("how many audits failed the title check this week") — that's a relational query pattern. NoSQL's flexible schema buys nothing here and makes ad-hoc reporting harder. |
| Compute for API/worker tiers | **Containers on an autoscaling platform** (e.g. ECS Fargate / Render / Fly) | AWS Lambda | Lambda's cold starts would show up directly in the response-time SLA, and Lambda's stateless-per-invocation model fights against connection pooling to Redis/Postgres, which containers handle naturally with a long-lived connection pool. Fargate/Render-style containers give predictable warm capacity. |
| Request model | **Async (202 + polling)** for the audit endpoint | Fully synchronous, just with more instances | A purely synchronous design ties API capacity directly to how slow the *target* website is, which the service doesn't control. Async decouples "how fast can we accept requests" (fully in our control) from "how fast can we audit a page" (partly not), which is the only way to hold a response-time SLA when the SLA is about *our* API, not the internet at large. |

---

## 3. Failure mode analysis

### Failure mode 1 — A target website is slow or hangs

**What happens without mitigation:** many audit jobs pile up waiting on
the same slow/unresponsive site, tying up worker capacity that other,
unrelated jobs need.

**Mitigation:**
- Per-request timeout (already 8s in Task A) caps the damage from any
  single job.
- **Per-domain circuit breaker**: if a domain fails or times out
  repeatedly in a short window, stop sending it new requests for a cool-off
  period and fail those jobs fast with a clear error, instead of letting
  workers queue up behind a site that's clearly down.
- Because workers are decoupled from the API tier, a stuck job degrades
  worker throughput, not client-facing response time for the `202`
  acceptance — the SLA on *accepting* work stays intact even when a
  target site is misbehaving.

### Failure mode 2 — Queue backlog grows faster than workers can drain it

**What happens without mitigation:** during a genuine spike (or a bug that
causes retries to loop), the queue grows unbounded, job completion times
balloon, and clients waiting on `GET /audit/{job_id}` see indefinitely
delayed results.

**Mitigation:**
- Workers autoscale on **queue depth** (see §1), not CPU.
- A **maximum queue depth** is enforced: once hit, new `POST /audit`
  requests get a fast `503 Service Unavailable` with a `Retry-After`
  header, rather than accepting work with no realistic chance of meeting
  the SLA. Failing fast and honestly beats accepting a job and quietly
  breaking the SLA later.
- Alert on **queue age** (time since the oldest unprocessed job was
  enqueued), not just depth — depth alone can look fine while the oldest
  job is stuck for reasons unrelated to volume (e.g. failure mode 1).

### Failure mode 3 — Redis becomes a bottleneck or goes down

**What happens without mitigation:** Redis backs both the cache and the
rate limiter. If it's slow or unavailable, every request either fails or
degrades, since both cache checks and rate-limit checks are on the request
path.

**Mitigation:**
- Use managed Redis with automatic replica failover, not a single
  self-managed instance.
- **Fail open on rate-limiting, fail closed on nothing else**: if Redis is
  unreachable, the documented choice is to let requests through
  unrate-limited rather than reject all traffic — a temporarily
  unenforced rate limit is a much smaller problem than a full outage. This
  is a deliberate tradeoff, not an oversight, and it's the kind of call
  that should be written down rather than discovered during an incident.
- Cache checks fail open too (treat a cache-check failure as a cache miss
  and proceed to enqueue), so a degraded Redis costs latency/cost, not
  correctness or availability.
- Monitor Redis connection count and command latency directly, not just
  inferred from API latency, so a Redis problem is diagnosed as a Redis
  problem immediately.

---

## 4. Observability and rollback

### What to monitor

| Metric | Why it matters |
|---|---|
| Request rate + error rate (4xx/5xx), per endpoint | Baseline health signal |
| p50 / p95 / p99 latency on `POST /audit` (the `202` acceptance, not job completion) | This is the actual SLA metric |
| Job completion time (enqueue → complete), p50/p95 | The user-facing "how long until I have my result" metric |
| Queue depth and queue age (oldest unprocessed job) | Leading indicator of failure mode 2, before it shows up in completion time |
| Worker throughput (jobs/sec) and worker error rate | Distinguishes "we're slow" from "we're failing" |
| Cache hit ratio | Falling hit ratio means more load is landing on workers/target sites than expected |
| Rate-limit rejection rate (429s) | Distinguishes legitimate abuse from a limit set too aggressively |
| Redis latency and connection count | Isolates failure mode 3 quickly |
| Upstream fetch failure rate (502s), broken down by target domain | Isolates failure mode 1 — a spike scoped to one domain is very different from a broad spike |

### Alert thresholds (starting points, tuned after real traffic data)

- p95 acceptance latency > SLA target, sustained 5 minutes → page on-call
- Queue age > 2 minutes, sustained 5 minutes → page on-call
- Error rate > 2% over 5 minutes → page on-call
- Redis latency > 50ms p95, sustained 5 minutes → page on-call
- Any single target domain responsible for >30% of 502s in a 10-minute
  window → informational alert only (likely the domain, not us) — this
  distinction matters so on-call isn't paged for a problem outside the
  service's control.

### Rollback

- Deploys go through a **canary**: new version takes a small percentage of
  traffic first; error rate and p95 latency on the canary are compared
  against the current baseline for a fixed window (e.g. 10 minutes) before
  full rollout.
- **Automatic rollback trigger**: if the canary's error rate or p95
  latency exceeds baseline by a set margin during that window, traffic is
  automatically reverted to the previous version — no human needs to be
  watching at 3am for a bad deploy to get pulled back.
- The previous container image is always kept ready to redeploy instantly
  (no rebuild needed) — rollback is a deploy of an existing, already-tested
  artifact, not a new build under pressure.
- Database migrations that ship alongside a deploy are written to be
  backward-compatible with the previous app version for at least one
  release cycle, so a rollback of the app never requires an emergency
  rollback of the schema too.

---

## What carries over from Task A unchanged

The actual audit logic (`fetch_and_audit` — fetching a page, checking
title/meta/h1/links/timing) doesn't change at all in this design. Scaling
this service is entirely about what surrounds that logic — where state
lives, how work gets distributed, and how the system behaves when
something upstream misbehaves — not about rewriting the thing that does
the actual auditing. That's deliberate: the part that was tested and
proven correct in Task A stays exactly as it was.
