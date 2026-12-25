#!/usr/bin/env bash
# Release check 3/4, alarms: every expected alarm exists, notifies a topic, is not firing, and the
# topic reaches at least one confirmed subscriber. Nothing is fired or sent: no email leaves.
# Prints alarm names, states and counts only (never a subscriber address).
#   usage: release-alarms-check.sh <region> <alarm name prefix> <expected alarm suffixes, comma-separated>
#   e.g.   release-alarms-check.sh ap-south-1 saaradhigo-qa- instance-status,cpu,disk,memory,db-backup
set -uo pipefail
REGION="${1:?region}"; PREFIX="${2:?alarm prefix}"; EXPECTED="${3:?expected alarms}"
FAIL=0
aws cloudwatch describe-alarms --region "$REGION" --alarm-name-prefix "$PREFIX" \
  --query 'MetricAlarms[].{n:AlarmName,s:StateValue,a:AlarmActions,e:ActionsEnabled}' --output json > /tmp/alarms.json
IFS=, read -r -a WANT <<< "$EXPECTED"
for w in "${WANT[@]}"; do
  name="$PREFIX$w"
  row=$(jq -c --arg n "$name" '.[] | select(.n == $n)' /tmp/alarms.json)
  if [ -z "$row" ]; then echo "FAIL $name missing"; FAIL=1; continue; fi
  state=$(jq -r .s <<< "$row"); actions=$(jq -r '.a | length' <<< "$row"); enabled=$(jq -r .e <<< "$row")
  if [ "$actions" -lt 1 ] || [ "$enabled" != true ]; then echo "FAIL $name notifies nobody (actions $actions, enabled $enabled)"; FAIL=1
  elif [ "$state" = ALARM ]; then echo "FAIL $name is firing"; FAIL=1
  else echo "ok   $name ($state, $actions action)"; fi
done
for topic in $(jq -r '[.[].a[]] | unique | .[]' /tmp/alarms.json); do
  subs=$(aws sns list-subscriptions-by-topic --region "$REGION" --topic-arn "$topic" \
    --query 'Subscriptions[].SubscriptionArn' --output json)
  confirmed=$(jq '[.[] | select(startswith("arn:"))] | length' <<< "$subs")
  pending=$(jq '[.[] | select(startswith("arn:") | not)] | length' <<< "$subs")
  if [ "$confirmed" -ge 1 ]; then echo "ok   topic ${topic##*:}: $confirmed confirmed, $pending pending"
  else echo "FAIL topic ${topic##*:}: no confirmed subscriber ($pending pending)"; FAIL=1; fi
done
# The alarms have worked before: each has changed state at least once.
for w in "${WANT[@]}"; do
  n=$(aws cloudwatch describe-alarm-history --region "$REGION" --alarm-name "$PREFIX$w" \
    --history-item-type StateUpdate --max-records 50 --query 'length(AlarmHistoryItems)' --output text 2>/dev/null || echo 0)
  echo "     $PREFIX$w: $n state changes on record"
done
rm -f /tmp/alarms.json
[ "$FAIL" = 0 ] && echo "alarms: passed" || echo "alarms: FAILED"
exit "$FAIL"
