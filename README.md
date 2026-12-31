# Rate Limiter Lab

![CI](https://github.com/Aya04LA/ratelimiter-lab/actions/workflows/ci.yml/badge.svg)

A rate limiter stops one client from sending too many requests. This one implements the four classic algorithms on top of Redis, with a live page that sends the same traffic to all four, so you can watch where they disagree.

![The Boundary attack: ten requests just before a window ends and ten just after. Fixed window lets all 20 through although the limit is 10; the other three hold](docs/boundary-attack.gif)

*The Boundary attack: 10 requests just before a window ends, 10 more just after. Fixed window lets all 20 through.*

## What it shows

| | |
|---|---|
| **Correctness under concurrency** | Every check is one atomic Redis Lua script, so there are no read-modify-write races. Tests send 500 requests at once, more than there are Redis connections, and exactly 10 get through. |
| **Horizontal scalability** | The app is stateless. `docker compose up` runs 3 instances behind nginx sharing one Redis, and the limits stay global. CI starts that stack and checks it. |
| **Algorithm tradeoffs** | The "Boundary attack" button shows fixed window letting through **2x the limit** while sliding log holds exactly. |
| **Failure handling** | If Redis goes down the API fails open (configurable). If Redis hangs, a request gives up after about 500 ms. |
| **API design** | `RateLimit-*` and `Retry-After` headers, plus a `/v1/check` endpoint so other services can use it. |
| **Interface** | One HTML file, no framework. Works on phones, by keyboard and with a screen reader's announcements; honours reduced-motion, reduced-transparency and high-contrast settings. |
| **Testing** | The algorithm tests run on both backends, then random traffic with misbehaving clocks compares the two. CI uses a real Redis. |

## Architecture

```mermaid
flowchart LR
    C[Clients] --> LB[Load balancer]
    LB --> A1[FastAPI #1]
    LB --> A2[FastAPI #2]
    LB --> A3[FastAPI #N]
    A1 & A2 & A3 -->|"EVALSHA (1 round trip)"| R[(Redis<br/>atomic Lua scripts)]
```

```
app/
├── main.py                  HTTP layer: endpoints, headers, fail-open policy
├── config.py                env-based settings
├── limiter/
│   ├── algorithms.py        the 4 algorithms: time math, key layout, Retry-After
│   ├── models.py            Rule, Decision
│   └── backends/
│       ├── redis_backend.py Lua scripts, one per algorithm
│       └── memory.py        same logic in Python, for dev and tests
└── static/index.html        the visual demo (vanilla JS + canvas)
```

**The split that makes this testable:** algorithms compute everything time-dependent (window boundaries, weights, refill rates) and pass `now` in. Backends only do the read-check-write step that must be atomic. With an injected clock, the tests control time exactly: no `sleep()`, and the whole suite runs in a few seconds.

## The algorithms

| Algorithm | Memory per client | Accuracy | Bursts | Used by |
|---|---|---|---|---|
| **Fixed window** | O(1): one counter | Up to **2x** at window edges | Edge bursts | Simple quotas |
| **Sliding log** | O(limit): a timestamp per request | Exact | None | Low limits where precision matters |
| **Sliding window counter** | O(1): two counters | Close (assumes even spread in the previous window) | Smoothed | [Cloudflare](https://blog.cloudflare.com/counting-things-a-lot-of-different-things/) |
| **Token bucket** | O(1): tokens + timestamp | Exact average rate | Up to capacity, by design | [AWS API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html), [Stripe](https://stripe.com/blog/rate-limiters) |

Try **Boundary attack** on the demo: it sends `limit` requests just before a window boundary and `limit` more just after. Fixed window accepts all of them. Sliding log rejects the whole second burst, and the sliding window counter nearly always does. Token bucket allows a few extra, because tokens were refilled in the meantime: it enforces an *average* rate. A client that drains the bucket and then uses every refill can get almost 2x the limit into one window.

## Design decisions & tradeoffs

**Lua scripts instead of `MULTI`/`WATCH`.** Optimistic transactions retry under contention, which is exactly when a rate limiter is busiest. A script runs atomically on the server with no retries and in one round trip.

**Time comes from the app, not Redis.** Passing `now` in keeps the algorithms testable with a fake clock. The cost is that servers' clocks disagree a little, and that requests overtake each other on the way to Redis. So the scripts never move a stored time backwards. The first version did: a token bucket then refilled the same interval twice, and with clocks 0.1 s apart, a client allowed 19 requests got up to 116. The alternative is `redis.call('TIME')` inside the scripts: one clock for everybody, but harder to test.

**A full connection pool must wait, not fail.** redis-py's default async pool raises an error beyond 100 connections. That looked like an outage, so the limiter failed open during exactly the kind of burst it exists for. It now waits for a free connection, for up to 500 ms.

**Floats cross the Lua boundary as `%.17g` strings.** Redis truncates the numbers a script returns to integers. 17 significant digits bring a double back unchanged.

**Cluster-ready keys.** Keys look like `rl:swc:{client}:171234567`, ending in the window's number. The `{client}` hash tag puts all of a client's keys on one Redis Cluster shard, which the sliding window counter needs because its script reads two keys at once.

**Fail open by default.** For most APIs, briefly not rate-limiting is better than a full outage caused by the limiter. Set `FAIL_OPEN=false` for cases like login-attempt limits, where failing closed is safer.

**Every key has a TTL.** Idle clients cost nothing. Keys expire after one or two windows. The Docker stack also sets `allkeys-lru`: if Redis fills up, it forgets the clients seen longest ago, whose limits then start again.

**Denied requests don't consume quota.** Every script checks before it increments, so a client hammering a 429 doesn't push its own reset time further out.

## Protecting the public demo

Who limits the limiter? Once online, the demo is open to everyone, and a free Redis plan has a monthly quota, so:

- each address, and everybody together, has an hourly number of checks (`GUARD_PER_IP`, `GUARD_TOTAL`). They are counted in the app's memory, so a refusal costs no Redis command. Each instance counts for itself: this slows abuse down, it doesn't make it impossible;
- the address comes from a header that the platform sets, never from one the visitor can write. In the Docker stack, nginx replaces `X-Forwarded-For` for the same reason;
- `/v1/check` accepts limits up to 1,000 and windows up to an hour, because a sliding log stores about 130 bytes per request;
- the page stops sending when its tab is hidden, and after a minute of steady traffic;
- Redis gets a hash of the address, never the address, and forgets it within seconds.

## Performance

[`loadtest/k6.js`](loadtest/k6.js) against the Docker stack: it climbs to 2,000 requests/s from 500 clients, stays there for a minute, and spreads them over the four algorithms.

Six runs on GitHub Actions machines (31 December 2026). Each has 4 vCPUs, shared by k6, nginx, 3 app instances and Redis:

| | Fastest run | Slowest run |
|---|---|---|
| Processor | Intel Xeon 6975P-C | AMD EPYC 7763 |
| Median latency | 0.7 ms | 1.4 ms |
| p95 | 1.5 ms | 31 ms |
| p99 | 4.3 ms | 182 ms |
| Failed or unchecked requests | 0 of 218,999 | 0 of 217,477 |

The other four were in between, without errors either. The slowest machine is at its limit: it missed the p99 goal of 100 ms, and k6 fell 0.7% short of the requests it wanted to send. 2,000 requests/s is all this test asks for, so it doesn't show the maximum of the faster ones.

Repeating the test paid off: a single good run had hidden two problems.

- On a slow machine, the first version was overloaded. Median latency was 148 ms, and 2% of the requests failed open. Logging every request and a convenient but slow middleware were part of the cost; both are gone.
- The app closed idle connections after 5 s while nginx kept using them for 60 s, which cost 1.3% of the requests in one run. The app now waits longer than nginx.

To repeat it, start the *Load test* workflow, or run `docker compose up --build --detach --wait` and then `k6 run loadtest/k6.js`.

## Scaling it further

What I'd change at 100x the traffic:

1. **Redis Cluster.** The hash-tagged keys already shard cleanly by client.
2. **Local pre-check.** Cache "this client is over its limit until T" in each app instance's memory, so repeat offenders never reach Redis. This trades a little accuracy for a large drop in Redis load.
3. **Batching for very hot keys.** Each instance reserves N tokens in one call instead of 1 per request, cutting Redis calls by N in exchange for slightly less precise limits.
4. **Multi-region.** A Redis per region with per-region limits, or async replication of approximate counts. Strict global limits across regions cost a cross-region round trip per request.
5. **Config as data.** Store rules per API key or plan in Redis, so limits change without a deploy.

## Running it

**Locally, no Redis needed** (uses the in-memory backend):

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
# → http://localhost:8000
```

**Full distributed setup** (3 app instances + nginx + Redis):

```bash
docker compose up --build
# → http://localhost:8080  ("Instances seen" climbs to 3)
```

**Tests:**

```bash
pytest                                        # memory + fakeredis
REDIS_TEST_URL=redis://localhost:6379 pytest  # against a real Redis (deletes its rl:* keys)
ruff check . && ruff format --check .
```

**Deploy (free, no card):** import the repo on [Vercel](https://vercel.com/new), then add **Upstash for Redis** from the project's *Storage* tab. That sets `REDIS_URL`/`KV_URL` automatically, and every push to `main` redeploys. `api/index.py` exposes the FastAPI app as a serverless function. Because each request may hit a fresh function instance, Redis is required there: the in-memory backend would give every instance its own counters. Upstash's free tier has a monthly command quota, so run the k6 test against the Docker stack, not the deployed demo. If the quota runs out, checks fail open and the page says so.

**Alternatives:** `render.yaml` is a Render Blueprint (web service + Key Value). The Dockerfile runs anywhere that runs containers. Behind a proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address, or every visitor will look like the same one.

## API

| Endpoint | Description |
|---|---|
| `GET /api/demo/{algorithm}` | Sample endpoint protected by the default rule. 200 or 429. |
| `POST /v1/check` | `{key, algorithm, limit, window}` → `{allowed, remaining, retry_after, ...}` |
| `GET /api/algorithms` | Algorithm metadata + server time |
| `GET /health` | Is Redis reachable? 503 if not |
| `GET /health/live` | Is the app up? For restarts and load balancers: during a Redis outage the app still answers |
| `GET /docs` | Interactive OpenAPI docs |

Configuration via environment: `REDIS_URL` (empty means in-memory), `DEFAULT_LIMIT` (10), `DEFAULT_WINDOW` (10 seconds), `FAIL_OPEN` (true), `CLIENT_IP_HEADER` (none), `GUARD_PER_IP` and `GUARD_TOTAL` (checks per hour, 0 = no limit).

The headers are the separate ones of the early [IETF drafts](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/), which many clients know. Later drafts merge them into `RateLimit` and `RateLimit-Policy`.

## Licence

[MIT](LICENSE)
