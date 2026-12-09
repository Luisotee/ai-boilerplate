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
import tomllib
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


def lock_versions(path: Path) -> dict[str, set[str]]:
    """Package name -> every version pinned for it in a uv.lock."""
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    versions: dict[str, set[str]] = {}
    for pkg in data.get("package", []):
        name, version = pkg.get("name"), pkg.get("version")
        if name and version:
            versions.setdefault(name, set()).add(version)
    return versions


def lock_drift(bot: Path, core: dict[str, set[str]]) -> list[str]:
    """Core-locked packages whose versions differ (or are absent) in the bot's lock."""
    lock = bot / "uv.lock"
    if not lock.is_file():
        return [
            f"bot {bot.name} has no uv.lock: seed it with `cp packages/ai-api/uv.lock {lock.parent}/` then `uv lock --project {lock.parent}`"
        ]
    theirs = lock_versions(lock)
    drift = []
    for name, versions in sorted(core.items()):
        if name == "ai-api":
            continue
        if name not in theirs:
            drift.append(f"bot {bot.name}: lock is missing core package {name}")
        elif theirs[name] != versions:
            drift.append(
                f"bot {bot.name}: {name} is {sorted(theirs[name])} but core locks {sorted(versions)}"
            )
    return drift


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
        DATABASE_URL="postgresql://check_boot:check_boot@127.0.0.1:5432/check_boot",
    )
    failed = 0
    core_lock = lock_versions(ROOT / "packages" / "ai-api" / "uv.lock")
    for bot_dir in (ROOT / "bots").glob("*"):
        if not bot_dir.is_dir():
            continue
        drift = lock_drift(bot_dir, core_lock)
        if drift:
            failed += 1
            print("FAIL bot lock\n" + "\n".join(drift) + "\n", file=sys.stderr)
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
