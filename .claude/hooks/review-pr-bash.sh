#!/usr/bin/env bash
# PreToolUse guard for the read-only review-pr subagent (.claude/agents/review-pr.md).
#
# The reviewer reads untrusted PR text (diff, title, comments). This hook makes
# "read-only" enforced rather than promised: only an allowlist of read-only
# git/gh commands runs, and shell operators, redirects, substitutions, quotes and
# backslashes are refused, so injected instructions cannot write files, run
# programs or reach the network. It is an execution guard, not a confidentiality
# boundary: `rg` and `git diff --no-index` still read paths on disk. Exit 2
# blocks the call and feeds stderr back to the agent.
set -euo pipefail

deny() {
  echo "review-pr is read-only: $1. Allowed: git status|branch|log|diff|show|rev-parse|ls-files|blame|merge-base|describe (optionally 'git -C <dir> ...'), gh pr view|diff|list|checks, gh repo view, rg. No shell operators, redirects, substitutions, quotes or backslashes." >&2
  exit 2
}

input=$(cat)
cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // empty' 2>/dev/null || true)
[ -n "$cmd" ] || deny "could not read the Bash command"

# Quotes are refused because `read -r -a` keeps them in the tokens while the
# shell would strip them before running the command: `rg "--pre=sh" x .` passed
# this check and rg then ran `sh`. Backslashes would let a token be spelled past
# the option checks the same way.
case "$cmd" in
  *';'* | *'|'* | *'&'* | *'>'* | *'<'* | *'`'* | *'$('* | *'${'* | *$'\n'* | *$'\r'* | \
    *'"'* | *"'"* | *\\*)
    deny "shell operators, redirects, substitutions, quotes and backslashes are not allowed"
    ;;
esac

read -r -a tokens <<<"$cmd"
[ "${#tokens[@]}" -gt 0 ] || deny "empty command"
program=${tokens[0]}

case "$program" in
  git)
    i=1
    if [ "${tokens[$i]:-}" = "-C" ]; then i=$((i + 2)); fi
    sub=${tokens[$i]:-}
    case "$sub" in
      branch)
        # `git branch <name>` creates a ref and -d/-m/-f edit refs: allow only
        # listing and filtering flags, each with at most its single argument.
        expect_arg=0
        for token in "${tokens[@]:$((i + 1))}"; do
          if [ "$expect_arg" = 1 ]; then
            expect_arg=0
            continue
          fi
          case "$token" in
            -a | --all | -r | --remotes | -v | -vv | --verbose | --no-abbrev | \
              --column | --no-column | --ignore-case | --show-current) ;;
            --list | -l | --contains | --no-contains | --merged | --no-merged | --points-at)
              expect_arg=1
              ;;
            --format=* | --sort=* | --abbrev=*) ;;
            -*) deny "git branch option $token is not allowed" ;;
            *) deny "git branch with a positional argument is not allowed" ;;
          esac
        done
        ;;
      status | log | diff | show | rev-parse | ls-files | blame | merge-base | describe) ;;
      *) deny "git $sub is not allowed" ;;
    esac
    for token in "${tokens[@]}"; do
      case "$token" in
        -c | -c=* | --output | --output=* | -O | --ext-diff)
          deny "git option $token is not allowed"
          ;;
      esac
    done
    ;;
  gh)
    case "${tokens[1]:-}" in
      pr)
        case "${tokens[2]:-}" in
          view | diff | list | checks) ;;
          *) deny "gh pr ${tokens[2]:-} is not allowed" ;;
        esac
        ;;
      repo)
        [ "${tokens[2]:-}" = "view" ] || deny "gh repo ${tokens[2]:-} is not allowed"
        ;;
      *) deny "gh ${tokens[1]:-} is not allowed" ;;
    esac
    ;;
  rg | grep)
    # `rg --pre <program>` runs that program for every file: a way out of the
    # read-only allowlist that shell-operator checks cannot see.
    for token in "${tokens[@]}"; do
      case "$token" in
        --pre | --pre=*) deny "rg --pre is not allowed" ;;
      esac
    done
    ;;
  *) deny "$program is not allowed" ;;
esac

exit 0
