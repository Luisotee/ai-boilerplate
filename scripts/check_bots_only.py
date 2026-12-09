#!/usr/bin/env python3
"""Fail when a commit or branch changes a tracked path outside ``bots/``.

For the terrakrya/bots superproject (core is a git subtree under ``bots/``):
changes to core come only from merging ``upstream/main``.

- Pre-commit (default): reads the staged files. During a merge it compares each
  staged path outside ``bots/`` with the tree a clean merge would produce, so a
  merge that only brings upstream core passes; any hand edit fails.
- ``--branch``: fails when ``HEAD`` differs from ``<upstream>/main`` outside
  ``bots/``.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise SystemExit(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def outside_bots(paths: list[str]) -> list[str]:
    return [p for p in paths if p and not (p == "bots" or p.startswith("bots/"))]


def staged_paths() -> list[str]:
    out = git("diff", "--cached", "--name-only", "--no-renames")
    return [line for line in out.splitlines() if line]


def merge_head() -> str | None:
    # ``git rev-parse`` also works in a worktree, where ``.git`` is a file.
    head = git("rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).strip()
    return head or None


def check_merge(staged: list[str], merge_commit: str) -> int:
    tree_line = git("merge-tree", "--write-tree", "HEAD", merge_commit).splitlines()[0]
    tree = tree_line.split()[0] if tree_line else ""
    if not tree:
        print("check_bots_only: could not compute the clean merge tree", file=sys.stderr)
        return 2
    bad = []
    for path in outside_bots(staged):
        index = git("rev-parse", f":{path}", check=False).strip()
        merged = git("rev-parse", f"{tree}:{path}", check=False).strip()
        if index != merged:
            bad.append(path)
    return report(bad, "this merge edits core files by hand")


def check_staged(staged: list[str]) -> int:
    return report(outside_bots(staged), "this commit stages files outside bots/")


def check_branch(upstream: str) -> int:
    remote = f"{upstream}/main"
    if (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", remote],
            cwd=ROOT,
            capture_output=True,
        ).returncode
        != 0
    ):
        print(
            f"check_bots_only: remote branch '{remote}' not found. "
            "Add it: `git remote add upstream https://github.com/Luisotee/ai-boilerplate`",
            file=sys.stderr,
        )
        return 2
    base = git("merge-base", "HEAD", remote).strip()
    out = git("diff", "--name-only", base, "HEAD", "--", ".", ":(exclude)bots/")
    return report([p for p in out.splitlines() if p], "this branch changes core files")


def report(bad: list[str], why: str) -> int:
    if not bad:
        return 0
    print(f"check_bots_only: {why}:", file=sys.stderr)
    for path in bad:
        print(f"  {path}", file=sys.stderr)
    print(
        "Core changes must come from `git merge upstream/main`, not hand edits.",
        file=sys.stderr,
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", action="store_true", help="check HEAD against upstream/main")
    parser.add_argument("--upstream", default="upstream", help="remote name (default: upstream)")
    args = parser.parse_args()

    if args.branch:
        return check_branch(args.upstream)
    staged = staged_paths()
    if not staged:
        return 0
    merge_commit = merge_head()
    if merge_commit:
        return check_merge(staged, merge_commit)
    return check_staged(staged)


if __name__ == "__main__":
    raise SystemExit(main())
