#!/usr/bin/env bash
# Start a rolling instance refresh of one auto-scaling group and wait for it (production). If a
# refresh is already running (the other repo deploying), wait for it first, then start ours.
#   usage: roll-group.sh <asg-name> <min-healthy-percent>
set -euo pipefail
ASG="$1"
MIN_HEALTHY="$2"
status() {
  aws autoscaling describe-instance-refreshes --auto-scaling-group-name "$ASG" --max-records 1 \
    --query 'InstanceRefreshes[0].Status' --output text
}
for _ in $(seq 1 60); do
  case "$(status)" in Pending|InProgress|Cancelling|RollbackInProgress) sleep 20 ;; *) break ;; esac
done
DESIRED=$(aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$ASG" \
  --query 'AutoScalingGroups[0].DesiredCapacity' --output text)
if [ "$DESIRED" = "0" ]; then
  echo "$ASG has no instances yet; new instances boot with the recorded images."
  exit 0
fi
aws autoscaling start-instance-refresh --auto-scaling-group-name "$ASG" \
  --preferences "{\"MinHealthyPercentage\": $MIN_HEALTHY, \"InstanceWarmup\": 240}" >/dev/null
for _ in $(seq 1 90); do
  S=$(status)
  case "$S" in
    Successful) echo "$ASG refreshed"; exit 0 ;;
    Failed|Cancelled|RollbackSuccessful|RollbackFailed) echo "::error::$ASG refresh $S"; exit 1 ;;
  esac
  sleep 20
done
echo "::error::$ASG refresh did not finish in 30 minutes"
exit 1
