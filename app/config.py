import os
from dataclasses import dataclass


def _bool(value: str) -> bool:
    v = value.strip().lower()
    if v in {"1", "true", "yes", "on"}:
        return True
    if v in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"expected true or false, got {value!r}")


@dataclass(frozen=True)
class Settings:
    # Empty means use the in-process memory backend (single instance only).
    redis_url: str | None = None
    default_limit: int = 10
    default_window: float = 10.0
    # When the backend is unreachable: True lets traffic through, False returns 503.
    fail_open: bool = True
    # The header in which the hosting platform puts the visitor's address, if it has its
    # own. Only name one that visitors can't set themselves. None: use the connection's.
    client_ip_header: str | None = None
    # Checks per hour that one address, and everybody together, may cost Redis.
    # Counted in each instance's memory, so that saying no is free. 0 means no limit.
    guard_per_ip: int = 0
    guard_total: int = 0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            # KV_URL is the name Upstash's Vercel integration may use instead.
            redis_url=os.environ.get("REDIS_URL") or os.environ.get("KV_URL") or None,
            default_limit=int(os.environ.get("DEFAULT_LIMIT", "10")),
            default_window=float(os.environ.get("DEFAULT_WINDOW", "10")),
            fail_open=_bool(os.environ.get("FAIL_OPEN", "true")),
            client_ip_header=os.environ.get("CLIENT_IP_HEADER") or None,
            guard_per_ip=int(os.environ.get("GUARD_PER_IP", "0")),
            guard_total=int(os.environ.get("GUARD_TOTAL", "0")),
        )
