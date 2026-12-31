"""Vercel can't be run here, but the two mistakes that broke the live site can be caught."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_no_rewrites():
    """A rewrite changes the path the app sees: every page became /api/index, a 404."""
    config = json.loads((ROOT / "vercel.json").read_text())
    assert not config.keys() & {"rewrites", "routes", "builds"}


def test_vercel_starts_the_file_with_its_settings():
    """Without an entrypoint, Vercel picks app/main.py and skips those settings."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    module, name = project["tool"]["vercel"]["entrypoint"].split(":")
    code = "import os; "
    code += f"from {module} import {name} as a; print(a.title, os.environ['CLIENT_IP_HEADER'])"
    env = {k: v for k, v in os.environ.items() if k != "CLIENT_IP_HEADER"}
    run = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert run.stdout.split()[-1:] == ["x-vercel-forwarded-for"], run.stderr
