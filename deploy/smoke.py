"""Checks a running compose stack: python3 deploy/smoke.py http://localhost:8080"""

import secrets
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1]
ALGORITHMS = ["fixed_window", "sliding_log", "sliding_window_counter", "token_bucket"]


def get(path, **headers):
    request = urllib.request.Request(BASE + path, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=10)
    except urllib.error.HTTPError as e:
        response = e
    return response.status, response.headers


def allowed(results):
    assert {status for status, _ in results} <= {200, 429}, results
    assert not any(h["X-RateLimit-Degraded"] for _, h in results), "Redis was not reached"
    return sum(status == 200 for status, _ in results)


with ThreadPoolExecutor(40) as pool:
    instances = {h["X-Served-By"] for _, h in pool.map(get, ["/health"] * 30)}
    print("instances:", len(instances))
    assert len(instances) == 3

    for name in ALGORITHMS:
        path, tab = f"/api/demo/{name}", {"X-Client-Id": secrets.token_hex(8)}
        n = allowed([f.result() for f in [pool.submit(get, path, **tab) for _ in range(200)]])
        print(f"{name}: {n} of 200 allowed, limit 10")
        # A window may end, or a token or two arrive, while the requests are running.
        assert 10 <= n <= (20 if name == "fixed_window" else 13)

    # A made-up X-Forwarded-For must not turn one visitor into many.
    spoofed = pool.map(
        lambda i: get("/api/demo/sliding_log", **{"X-Forwarded-For": f"9.9.9.{i}"}), range(50)
    )
    n = allowed(list(spoofed))
    print("spoofed addresses:", n, "of 50 allowed")
    assert n <= 13
print("ok")
