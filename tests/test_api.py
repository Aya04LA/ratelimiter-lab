import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.limiter import BackendUnavailable, MemoryBackend
from app.main import create_app


def make_client(clock, backend=None, **settings):
    s = Settings(redis_url=None, default_limit=3, default_window=10.0, **settings)
    app = create_app(s, backend if backend is not None else MemoryBackend(clock=clock), clock)
    return TestClient(app)


@pytest.fixture
def client(clock):
    with make_client(clock) as c:
        yield c


RULE = {"limit": 5, "window": 10}


class DownBackend(MemoryBackend):
    """Simulates Redis being unreachable."""

    name = "down"

    async def _fail(self, *args, **kwargs):
        raise BackendUnavailable("connection refused")

    fixed_window = sliding_window_counter = sliding_log = token_bucket = _fail

    async def ping(self) -> bool:
        return False


def test_index_serves_demo_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["backend"] == "memory"
    assert "X-Served-By" in r.headers


def test_algorithms_listing(client):
    body = client.get("/api/algorithms").json()
    assert {a["name"] for a in body["algorithms"]} == {
        "fixed_window",
        "sliding_log",
        "sliding_window_counter",
        "token_bucket",
    }
    assert body["limit"] == 3


@pytest.mark.parametrize(
    "algorithm", ["fixed_window", "sliding_log", "sliding_window_counter", "token_bucket"]
)
def test_demo_returns_429_with_standard_headers(client, algorithm):
    responses = [client.get(f"/api/demo/{algorithm}") for _ in range(4)]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert [r.headers["RateLimit-Remaining"] for r in responses] == ["2", "1", "0", "0"]
    assert responses[0].headers["RateLimit-Limit"] == "3"
    assert "Retry-After" not in responses[0].headers
    assert int(responses[-1].headers["Retry-After"]) >= 1


def test_demo_isolates_client_ids(client):
    for _ in range(3):
        client.get("/api/demo/token_bucket", headers={"X-Client-Id": "tab-a"})
    assert client.get("/api/demo/token_bucket", headers={"X-Client-Id": "tab-a"}).status_code == 429
    assert client.get("/api/demo/token_bucket", headers={"X-Client-Id": "tab-b"}).status_code == 200


def test_malformed_client_id_falls_back_to_ip(client):
    bad = {"X-Client-Id": "../../etc/passwd"}
    codes = [client.get("/api/demo/fixed_window", headers=bad).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    # Same bucket as a request with no id at all.
    assert client.get("/api/demo/fixed_window").status_code == 429


def test_unknown_algorithm_is_404(client):
    assert client.get("/api/demo/leaky_bucket").status_code == 404


def test_check_service(client):
    body = {"key": "user:42", "algorithm": "sliding_log", "limit": 2, "window": 60}
    results = [client.post("/v1/check", json=body).json()["allowed"] for _ in range(3)]
    assert results == [True, True, False]


def test_check_rules_do_not_share_state(client):
    base = {"key": "user:42", "algorithm": "fixed_window", "window": 60}
    client.post("/v1/check", json={**base, "limit": 1})
    assert client.post("/v1/check", json={**base, "limit": 1}).json()["allowed"] is False
    assert client.post("/v1/check", json={**base, "limit": 5}).json()["allowed"] is True


@pytest.mark.parametrize(
    "patch",
    [
        {"limit": 0},
        {"window": 0},
        {"window": 100_000},
        {"window": 0.01},
        {"limit": 100_000},
        {"algorithm": "nope"},
        {"key": ""},
        {"key": "has spaces"},
    ],
)
def test_check_validates_input(client, patch):
    body = {"key": "k", "algorithm": "token_bucket", "limit": 5, "window": 10, **patch}
    assert client.post("/v1/check", json=body).status_code == 422


def test_fail_open_when_backend_down(clock):
    with make_client(clock, DownBackend(), fail_open=True) as c:
        r = c.get("/api/demo/fixed_window")
        assert r.status_code == 200
        assert r.headers["X-RateLimit-Degraded"] == "1"
        assert c.get("/health").status_code == 503
        assert c.get("/health/live").status_code == 200
        r = c.post("/v1/check", json={"key": "k", "algorithm": "fixed_window", **RULE})
        assert r.json() == {"allowed": True, "degraded": True}


def test_fail_closed_when_backend_down(clock):
    with make_client(clock, DownBackend(), fail_open=False) as c:
        r = c.get("/api/demo/fixed_window")
        assert r.status_code == 503
        assert r.headers["Retry-After"] == "1"


def test_header_values(client, clock):
    clock.advance(3.5)  # the window ends in 6.5 s
    ok = [client.get("/api/demo/fixed_window") for _ in range(3)][-1]
    denied = client.get("/api/demo/fixed_window")
    assert ok.headers["RateLimit-Reset"] == "7"
    # Rounded up: told 6, a client would come back too early.
    assert denied.headers["Retry-After"] == "7"


@pytest.mark.parametrize("window", ["NaN", "Infinity", "-Infinity", "1e-300"])
def test_check_rejects_odd_numbers(client, window):
    body = f'{{"key":"k","algorithm":"token_bucket","limit":5,"window":{window}}}'
    r = client.post("/v1/check", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "window"]


# --- Who is asking, and the demo's own protection ----------------------------


def test_same_client_id_from_two_addresses_is_two_clients(clock):
    with make_client(clock, client_ip_header="x-real-visitor") as c:

        def get(ip):
            headers = {"X-Client-Id": "tab-a", "X-Real-Visitor": ip}
            return c.get("/api/demo/fixed_window", headers=headers).status_code

        assert [get("1.1.1.1") for _ in range(4)] == [200, 200, 200, 429]
        assert get("2.2.2.2") == 200


def test_forwarded_header_is_not_trusted_by_default(client):
    codes = [
        client.get("/api/demo/fixed_window", headers={"X-Forwarded-For": f"1.1.1.{i}"}).status_code
        for i in range(4)
    ]
    assert codes == [200, 200, 200, 429]


def test_addresses_are_not_stored(clock):
    backend = MemoryBackend(clock=clock)
    with make_client(clock, backend, client_ip_header="x-real-visitor") as c:
        c.get("/api/demo/fixed_window", headers={"X-Real-Visitor": "203.0.113.7"})
        c.get("/api/demo/fixed_window", headers={"X-Real-Visitor": "x" * 7000})
    assert len(backend) == 2
    assert not any("203.0.113.7" in key or len(key) > 100 for key in backend._data)


def test_guard_caps_each_address_whatever_id_it_sends(clock):
    with make_client(clock, client_ip_header="x-real-visitor", guard_per_ip=5) as c:

        def get(ip, i):
            headers = {"X-Client-Id": f"tab-{i}", "X-Real-Visitor": ip}
            return c.get("/api/demo/fixed_window", headers=headers)

        assert [get("1.1.1.1", i).status_code for i in range(6)] == [200] * 5 + [429]
        refused = get("1.1.1.1", 9)
        assert refused.headers["X-Demo-Guard"] == "1"
        assert int(refused.headers["Retry-After"]) == 720  # 5 an hour is one every 12 minutes
        assert get("2.2.2.2", 0).status_code == 200


def test_guard_caps_everybody_together_and_covers_check(clock):
    with make_client(clock, client_ip_header="x-real-visitor", guard_total=4) as c:
        body = {"key": "k", "algorithm": "fixed_window", **RULE}
        codes = [
            c.post("/v1/check", json=body, headers={"X-Real-Visitor": f"1.1.1.{i}"}).status_code
            for i in range(5)
        ]
        assert codes == [200] * 4 + [429]


# --- Settings ----------------------------------------------------------------


def test_settings_defaults(monkeypatch):
    for name in ("REDIS_URL", "KV_URL", "FAIL_OPEN", "GUARD_PER_IP", "GUARD_TOTAL"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert (s.redis_url, s.fail_open, s.guard_per_ip, s.guard_total) == (None, True, 0, 0)


@pytest.mark.parametrize("value,expected", [("false", False), ("0", False), ("Yes", True)])
def test_fail_open_values(monkeypatch, value, expected):
    monkeypatch.setenv("FAIL_OPEN", value)
    assert Settings.from_env().fail_open is expected


def test_misspelt_fail_open_is_an_error(monkeypatch):
    monkeypatch.setenv("FAIL_OPEN", "enabled")
    with pytest.raises(ValueError):
        Settings.from_env()
