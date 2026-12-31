import math
from dataclasses import dataclass

# Redis expires keys to the millisecond, so windows much shorter than this mean little.
MIN_WINDOW = 0.1


class BackendUnavailable(Exception):
    """The storage backend could not be reached (e.g. Redis is down)."""


@dataclass(frozen=True)
class Rule:
    """Allow `limit` requests per `window` seconds."""

    limit: int
    window: float

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("limit must be >= 1")
        if not (math.isfinite(self.window) and self.window >= MIN_WINDOW):
            raise ValueError(f"window must be a finite number of seconds, at least {MIN_WINDOW}")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    # Seconds until the limiter is back to a completely fresh state.
    reset_after: float
    # Seconds until the next request would be allowed (0 when allowed).
    retry_after: float
