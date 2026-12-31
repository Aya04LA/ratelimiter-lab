"""Vercel entrypoint: every route is rewritten here (see vercel.json)."""

import os

# Vercel sets this header itself, over anything the visitor sent.
os.environ.setdefault("CLIENT_IP_HEADER", "x-vercel-forwarded-for")
# The demo is public and its Redis plan has a monthly quota.
os.environ.setdefault("GUARD_PER_IP", "3000")
os.environ.setdefault("GUARD_TOTAL", "10000")

from app.main import app  # noqa: E402

__all__ = ["app"]
