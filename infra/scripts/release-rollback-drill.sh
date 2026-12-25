#!/usr/bin/env bash
# Release check 4/4, rollback drill (QA): put the previous backend image back, prove the API runs
# that commit, then roll forward to the current image and prove it again. QA is briefly on the
# older build (a few minutes). Prints commits, image tags and timings only.
#   usage: release-rollback-drill.sh <region> <api origin>
# Production rolls back the same way through deploy.yml (the recorded backend_image), see
# saaradhigo-internal-docs/docs/prod-release-checks.md.
set -euo pipefail
REGION="${1:?region}"; API="${2:?api origin}"
HERE=$(cd "$(dirname "$0")" && pwd)
PARAM=/saaradhigo/qa/deploy/backend_image
REPO=saaradhigo-qa/backend

running() { curl -fsS --max-time 15 "$API/version" | jq -r '.revision // empty' | cut -c1-7; }
wait_for() { # commit
  for _ in $(seq 1 30); do [ "$(running || true)" = "$1" ] && return 0; sleep 10; done
  return 1
}

CURRENT=$(aws ssm get-parameter --region "$REGION" --name "$PARAM" --query Parameter.Value --output text)
CUR_DIGEST=${CURRENT##*@}
CUR_COMMIT=$(running)
# The newest qa-<commit> tag in the registry that is not the current image.
PREV=$(aws ecr describe-images --region "$REGION" --repository-name "$REPO" --filter tagStatus=TAGGED \
  --query 'sort_by(imageDetails,&imagePushedAt)[].[imageDigest, imageTags[0]]' --output text \
  | awk -v cur="$CUR_DIGEST" '$1 != cur && $2 ~ /^qa-[0-9a-f]+$/' | tail -1)
[ -n "$PREV" ] || { echo "::error::No previous QA image to roll back to"; exit 1; }
PREV_DIGEST=$(cut -f1 <<< "$PREV"); PREV_TAG=$(cut -f2 <<< "$PREV"); PREV_COMMIT=${PREV_TAG#qa-}; PREV_COMMIT=${PREV_COMMIT:0:7}
echo "rollback: current $CUR_COMMIT, previous $PREV_COMMIT"
[ "$PREV_COMMIT" != "$CUR_COMMIT" ] || { echo "::error::Previous image is the same commit"; exit 1; }

restore() { aws ssm put-parameter --region "$REGION" --name "$PARAM" --type String --value "$CURRENT" --overwrite >/dev/null; }
trap 'echo "rollback: putting the current image back after a failure"; restore; "$HERE/qa-deploy.sh" "$REGION" >/dev/null || true' ERR

START=$(date +%s)
aws ssm put-parameter --region "$REGION" --name "$PARAM" --type String --value "${CURRENT%@*}@$PREV_DIGEST" --overwrite >/dev/null
"$HERE/qa-deploy.sh" "$REGION" > /tmp/rollback.log 2>&1 || { tail -5 /tmp/rollback.log; false; }
wait_for "$PREV_COMMIT" || { echo "rollback: FAILED (API never reported $PREV_COMMIT)"; false; }
echo "rollback: on $PREV_COMMIT after $(( $(date +%s) - START )) s"
bash "$HERE/release-smoke.sh" "$API" "${API/api./www.}" "${API/api./admin.}" "$PREV_COMMIT" | grep -E '^(FAIL|smoke:)' || true

START=$(date +%s)
restore
"$HERE/qa-deploy.sh" "$REGION" > /tmp/rollback.log 2>&1 || { tail -5 /tmp/rollback.log; false; }
wait_for "$CUR_COMMIT" || { echo "rollback: FAILED (API never came back to $CUR_COMMIT)"; false; }
trap - ERR
echo "rollback: forward again on $CUR_COMMIT after $(( $(date +%s) - START )) s"
rm -f /tmp/rollback.log
echo "rollback: passed"
