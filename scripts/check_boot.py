#!/usr/bin/env python3
"""Import-check the core and every ``bots/<name>/`` under the repo.

For each target it imports ``ai_api.main`` and the stream worker with a dummy
environment (no DB or Redis is contacted), loads ``BOT=<name>``, then runs
``ai_api.plugins.self_check()``. ``uv run --locked`` fails a stale bot lock, and
the error prints the fix.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = """
from ai_api.plugins import load_plugin, self_check

load_plugin()
import ai_api.main  # noqa: F401,E402
import ai_api.scripts.run_stream_worker  # noqa: F401,E402

problems = self_check()
if problems:
    raise SystemExit("self_check failed:\\n" + "\\n".join(problems))
print("ok")
"""


def targets():
    yield ROOT / "packages" / "ai-api", ""
    bots = ROOT / "bots"
    if bots.is_dir():
        for bot in sorted(p for p in bots.iterdir() if p.is_dir()):
            yield bot, bot.name


def main() -> int:
    base_env = dict(os.environ)
    base_env.pop("BOT", None)
    base_env.update(
        AI_API_KEY="check-boot",
        WHATSAPP_API_KEY="check-boot",
        GEMINI_API_KEY="check-boot",
        DATABASE_URL="sqlite:///check_boot.db",
    )
    failed = 0
    for project, bot in targets():
        env = dict(base_env)
        if bot:
            env["BOT"] = bot
        label = f"bot {bot}" if bot else "core"
        proc = subprocess.run(
            ["uv", "run", "--locked", "--project", str(project), "python", "-c", CODE],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )
        if proc.returncode != 0:
            failed += 1
            print(f"FAIL {label}\n{proc.stderr.strip()}\n", file=sys.stderr)
        else:
            print(f"ok   {label}")
    if failed:
        print(
            "A stale bot lock: run `uv lock --project bots/<name>` and commit the lock.",
            file=sys.stderr,
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
