#!/usr/bin/env bash
# Was this dev commit's exact code already tested by its pull request? (11 Dec, owner: "check only
# what is required; reducing the time does not mean losing quality".)
#
# Prints tested=true to $GITHUB_OUTPUT only when ALL of these hold; anything else (including any
# API or git error) prints tested=false and the full suite runs:
#   0. this run is a push to dev (never main, a PR, or a manual run);
#   1. the commit is the merge of a pull request into dev;
#   2. the PR was up to date: dev before the merge (the commit's first parent) is an ancestor of
#      the PR head. Then the code the PR run tested (refs/pull/N/merge = head merged with dev at
#      that time) is exactly the head's code;
#   3. the commit's tree is byte-for-byte the PR head's tree;
#   4. that PR head has a pull_request run of this workflow whose test suite AND Postgres
#      concurrency jobs both succeeded.
set -uo pipefail

full() {
  echo "tested=false" >> "$GITHUB_OUTPUT"
  echo "Full suite runs: $1"
  exit 0
}

[ "${GITHUB_EVENT_NAME:-}" = "push" ] && [ "${GITHUB_REF:-}" = "refs/heads/dev" ] \
  || full "not a push to dev (main, pull requests and manual runs always run everything)"

sha="$1"
repo="$GITHUB_REPOSITORY"

sel='[.[] | select(.merged_at != null and .base.ref == "dev")][0]'
num=$(gh api "repos/$repo/commits/$sha/pulls" --jq "$sel.number // empty") \
  || full "could not look up the pull request"
[ -n "$num" ] || full "this commit is not the merge of a pull request into dev"
head=$(gh api "repos/$repo/commits/$sha/pulls" --jq "$sel.head.sha // empty") \
  || full "could not look up the pull request"
[ -n "$head" ] || full "unreadable pull request"

git fetch -q --no-tags origin "refs/pull/$num/head" || full "PR #$num head not fetchable"
[ "$(git rev-parse FETCH_HEAD)" = "$head" ] || full "PR #$num head moved"
git merge-base --is-ancestor "$sha^1" "$head" \
  || full "PR #$num was not up to date with dev when merged"
[ "$(git rev-parse "$head^{tree}")" = "$(git rev-parse "$sha^{tree}")" ] \
  || full "the merged code differs from what PR #$num tested"

runs=$(gh api "repos/$repo/actions/workflows/deploy.yml/runs?event=pull_request&head_sha=$head&status=success&per_page=20" \
  --jq '[.workflow_runs[].id] | join(" ")') || full "could not list PR #$num's runs"
for run in $runs; do
  ok=$(gh api "repos/$repo/actions/runs/$run/jobs?per_page=50" \
    --jq '[.jobs[] | select((.name == "validate / test suite" or .name == "validate / postgres concurrency") and .conclusion == "success")] | length') \
    || full "could not read the jobs of run $run"
  if [ "$ok" = "2" ]; then
    echo "tested=true" >> "$GITHUB_OUTPUT"
    echo "PR #$num ran the full suite and the Postgres checks on this exact code (run $run): not repeated."
    exit 0
  fi
done
full "no passing pull_request run of PR #$num's head $head"
