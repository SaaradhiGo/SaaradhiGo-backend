#!/usr/bin/env bash
# Was this dev commit's exact code already tested by its pull request? (11 Dec, owner: "check only
# what is required; reducing the time does not mean losing quality".)
#
# Prints tested=true to $GITHUB_OUTPUT only when ALL of these hold; anything else runs the full suite:
#   1. the commit is the merge of a pull request into dev;
#   2. the commit's tree is byte-for-byte the PR head's tree (dev did not change underneath it);
#   3. that PR head has a pull_request run of this workflow whose test suite AND Postgres
#      concurrency jobs both succeeded.
# Never used for main: production always runs every check (see deploy.yml).
set -euo pipefail

sha="$1"
repo="$GITHUB_REPOSITORY"

full() {
  echo "tested=false" >> "$GITHUB_OUTPUT"
  echo "Full suite runs: $1"
  exit 0
}

pr=$(gh api "repos/$repo/commits/$sha/pulls" \
  --jq '[.[] | select(.merged_at != null and .base.ref == "dev")][0] // empty' 2>/dev/null) \
  || full "could not look up the pull request"
[ -n "$pr" ] || full "this commit is not the merge of a pull request into dev"
num=$(jq -r .number <<<"$pr")
head=$(jq -r .head.sha <<<"$pr")

git fetch -q --no-tags --depth=1 origin "refs/pull/$num/head" || full "PR #$num head not fetchable"
[ "$(git rev-parse FETCH_HEAD)" = "$head" ] || full "PR #$num head moved"
[ "$(git rev-parse "$head^{tree}")" = "$(git rev-parse "$sha^{tree}")" ] \
  || full "the merged code differs from what PR #$num tested (dev changed underneath it)"

runs=$(gh api "repos/$repo/actions/workflows/deploy.yml/runs?event=pull_request&head_sha=$head&status=success&per_page=20" \
  --jq '[.workflow_runs[].id] | join(" ")')
for run in $runs; do
  ok=$(gh api "repos/$repo/actions/runs/$run/jobs?per_page=50" \
    --jq '[.jobs[] | select((.name == "validate / test suite" or .name == "validate / postgres concurrency") and .conclusion == "success")] | length')
  if [ "$ok" = "2" ]; then
    echo "tested=true" >> "$GITHUB_OUTPUT"
    echo "PR #$num ran the full suite and the Postgres checks on this exact code (run $run): not repeated."
    exit 0
  fi
done
full "no passing pull_request run of PR #$num's head $head"
