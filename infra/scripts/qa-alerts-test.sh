#!/usr/bin/env bash
# QA alarm email check for .github/workflows/qa-ops.yml (round 20). Never prints the address.
#   mode=check  the alerts topic's email subscriptions: confirmed or still waiting for the click
#   mode=send   one test alarm: the QA CPU alarm set to ALARM (CloudWatch emails the topic); the next
#               evaluation puts it back to OK by itself, which sends the "OK" email
#   usage: qa-alerts-test.sh <region> <check|send>
set -euo pipefail
REGION="$1"
MODE="${2:-check}"
TOPIC=$(aws sns list-topics --region "$REGION" --query "Topics[?ends_with(TopicArn, ':saaradhigo-qa-alerts')].TopicArn | [0]" --output text)
[ -n "$TOPIC" ] && [ "$TOPIC" != "None" ] || { echo "::error::no saaradhigo-qa-alerts topic"; exit 1; }
subs=$(aws sns list-subscriptions-by-topic --region "$REGION" --topic-arn "$TOPIC" \
  --query "Subscriptions[?Protocol=='email'].SubscriptionArn" --output text)
confirmed=0; pending=0
for s in $subs; do
  if [ "$s" = "PendingConfirmation" ]; then pending=$((pending + 1)); else confirmed=$((confirmed + 1)); fi
done
echo "alerts topic: email subscriptions confirmed=$confirmed waiting_for_click=$pending"
case "$MODE" in
  check) ;;
  send)
    [ "$confirmed" -gt 0 ] || { echo "::error::no confirmed email subscription yet; click the AWS confirmation link first"; exit 1; }
    ALARM=saaradhigo-qa-cpu
    aws cloudwatch set-alarm-state --region "$REGION" --alarm-name "$ALARM" --state-value ALARM \
      --state-reason "QA round 20 test alarm (not a real problem; it returns to OK by itself)"
    echo "test alarm sent: $ALARM -> ALARM at $(date -u +%H:%M:%SZ)"
    aws cloudwatch describe-alarms --region "$REGION" --alarm-names "$ALARM" \
      --query 'MetricAlarms[0].[StateValue,AlarmActions[0]!=`null`]' --output text | sed 's/^/alarm state, has action: /'
    ;;
  *) echo "::error::mode must be check or send"; exit 1 ;;
esac
