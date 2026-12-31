"""Concurrency, clocks that disagree, expiry, and Redis failing."""

import asyncio
import os
import random
import time

import pytest

from app.config import Settings
from app.limiter import (
    ALGORITHMS,
    BackendUnavailable,
    FixedWindow,
    MemoryBackend,
    RedisBackend,
    Rule,
    SlidingLog,
    SlidingWindowCounter,
    TokenBucket,
)
from app.main import create_app

ALL = list(ALGORITHMS.values())
by_name = pytest.mark.parametrize("cls", ALL, ids=lambda c: c.name)
real_redis = pytest.mark.skipif(
    "REDIS_TEST_URL" not in os.environ, reason="needs a real Redis (REDIS_TEST_URL)"
)


# --- Many requests at once ---------------------------------------------------


@by_name
async def test_concurrent_requests_never_exceed_the_limit(cls, backend, clock):
    limiter = cls(backend, Rule(50, 10.0), clock)
    decisions = await asyncio.gather(*(limiter.hit("a") for _ in range(300)))
    assert sum(d.allowed for d in decisions) == 50


@real_redis
@by_name
async def test_burst_larger_than_the_connection_pool(cls):
    """A full pool must make requests wait, not make the limiter look down and fail open."""
    backend = RedisBackend.from_url(os.environ["REDIS_TEST_URL"])
    now = time.time()
    limiter = cls(backend, Rule(10, 10.0), lambda: now)
    try:
        decisions = await asyncio.gather(*(limiter.hit(f"burst{now}") for _ in range(500)))
    finally:
        await backend.close()
    assert sum(d.allowed for d in decisions) == 10


# --- Clocks ------------------------------------------------------------------


@by_name
async def test_skewed_clocks_do_not_let_more_through(cls, backend, clock):
    """Three instances whose clocks disagree by up to a second, 100 requests/s for 10 s."""

    async def allowed(skews):
        limiters = [
            cls(backend, Rule(10, 10.0), lambda s=s, t0=clock.t: clock.t + s) for s in skews
        ]
        start, count = clock.t, 0
        for i in range(1000):
            clock.t = start + i / 100
            count += (await limiters[i % 3].hit(f"skew{skews}")).allowed
        clock.t = start
        return count

    exact, skewed = await allowed((0, 0, 0)), await allowed((0, 0.5, 1))
    # The fastest clock sees old requests leave the window a second early. That is all it may gain.
    extra = 10 if cls in (FixedWindow, SlidingLog) else 1
    assert skewed <= exact + extra


async def test_token_bucket_does_not_refill_an_interval_twice(backend, clock):
    limiter = TokenBucket(backend, Rule(10, 10.0), clock)
    for _ in range(10):
        await limiter.hit("a")
    for _ in range(20):  # the clock swings by half a second, but never gains
        clock.advance(0.5)
        first = await limiter.hit("a")
        clock.advance(-0.5)
        second = await limiter.hit("a")
        assert not first.allowed and not second.allowed
    # Told how long to wait on its own clock, not on the faster one.
    assert second.retry_after == pytest.approx(1.0)


@by_name
async def test_backends_agree_on_random_traffic(cls, clock):
    """Memory and Redis must return the same decision, whatever the order of the clocks."""
    import fakeredis

    rng = random.Random(cls.name)
    for _ in range(12):
        rule = Rule(rng.randint(1, 12), rng.choice([0.5, 1.0005, 3.0, 7.0015, 10.0]))
        a = cls(MemoryBackend(clock=clock), rule, clock)
        b = cls(RedisBackend(fakeredis.FakeAsyncRedis(decode_responses=True)), rule, clock)
        for _ in range(60):
            step = rng.choice([0, 0.001, 0.05, 0.3]) * rule.window * rng.random()
            clock.advance(-step / 4 if rng.random() < 0.2 else step)
            assert await a.hit("k") == await b.hit("k")


@pytest.mark.parametrize("window", [1.0005, 7.0015, 0.1])
async def test_counter_finds_the_previous_window_whatever_its_length(backend, clock, window):
    limiter = SlidingWindowCounter(backend, Rule(5, window), clock)
    for i in range(1000, 1200):
        clock.t = (i + 0.999) * window
        assert (await limiter.hit(f"k{i}")).allowed
        for _ in range(4):
            await limiter.hit(f"k{i}")
        clock.t = (i + 1.001) * window
        assert not (await limiter.hit(f"k{i}")).allowed


async def test_log_entry_leaves_exactly_when_the_window_has_passed(backend, clock):
    limiter = SlidingLog(backend, Rule(2, 10.0), clock)
    for wait, expected in [(5, True), (5, True), (0, True), (0, False)]:
        assert (await limiter.hit("a")).allowed is expected
        clock.advance(wait)


# --- What is stored ----------------------------------------------------------


def redis_client(backend):
    if backend.name != "redis":
        pytest.skip("Redis only")
    return backend._r


@by_name
async def test_every_key_expires(cls, backend, clock):
    r = redis_client(backend)
    limiter = cls(backend, Rule(3, 10.0), clock)
    for _ in range(4):
        await limiter.hit("ttl")
    keys = [k async for k in r.scan_iter("rl:*")]
    assert keys
    for key in keys:
        assert 0 < await r.pttl(key) <= 20_000


async def test_denied_requests_do_not_count(backend, clock):
    r = redis_client(backend)
    limiter = FixedWindow(backend, Rule(3, 10.0), clock)
    for _ in range(10):
        await limiter.hit("a")
    assert [await r.get(k) async for k in r.scan_iter("rl:*")] == ["3"]


@pytest.mark.parametrize("key", ["user:42", "}x", "a}b{c", "{}", "100%"])
async def test_keys_of_one_client_share_a_cluster_slot(clock, key):
    from redis.crc import key_slot

    seen = []

    class Spy(MemoryBackend):
        async def sliding_window_counter(self, curr_key, prev_key, *args):
            seen.append((curr_key, prev_key))
            return await super().sliding_window_counter(curr_key, prev_key, *args)

    for i in range(20):
        await SlidingWindowCounter(Spy(clock), Rule(3, 10.0), clock).hit(key)
        clock.t += 10 * i
    slots = {key_slot(k.encode()) for pair in seen for k in pair}
    assert len(slots) == 1


async def test_empty_key_is_refused(clock):
    with pytest.raises(ValueError):
        await FixedWindow(MemoryBackend(clock), Rule(3, 10.0), clock).hit("")


# --- Redis failing -----------------------------------------------------------


async def test_unreachable_redis_raises_backend_unavailable():
    backend = RedisBackend.from_url("redis://127.0.0.1:1")
    with pytest.raises(BackendUnavailable):
        await FixedWindow(backend, Rule(3, 10.0)).hit("a")
    assert await backend.ping() is False
    await backend.close()


async def test_hanging_redis_gives_up_quickly():
    async def never_answer(reader, writer):
        await reader.read()
        writer.close()

    server = await asyncio.start_server(never_answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    backend = RedisBackend.from_url(f"redis://127.0.0.1:{port}")
    start = time.monotonic()
    with pytest.raises(BackendUnavailable):
        await FixedWindow(backend, Rule(3, 10.0)).hit("a")
    assert time.monotonic() - start < 2
    await backend.close()
    server.close()


def test_app_fails_open_when_redis_is_unreachable():
    from fastapi.testclient import TestClient

    with TestClient(create_app(Settings(redis_url="redis://127.0.0.1:1"))) as c:
        r = c.get("/api/demo/token_bucket")
        assert (r.status_code, r.headers["X-RateLimit-Degraded"]) == (200, "1")
