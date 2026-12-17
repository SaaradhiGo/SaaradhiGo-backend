#!/usr/bin/env bash
# Read-only money state of a QA rider's newest trips, for .github/workflows/qa-ops.yml.
# The command prints ids, statuses, amounts, gateway and method fields only; never personal data.
#   usage: qa-trip-payments.sh <region> [rider id] [trip count]
set -euo pipefail
REGION="$1"
RIDER="${2:-69}"
LIMIT="${3:-5}"
[[ "$RIDER" =~ ^[0-9]{1,9}$ ]] || { echo "::error::rider must be a user id"; exit 1; }
[[ "$LIMIT" =~ ^[0-9]{1,2}$ ]] || { echo "::error::trip count must be 1-20"; exit 1; }
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_trip_payments --rider $RIDER --limit $LIMIT\"]}"
cmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
  --parameters "$params" --timeout-seconds 600 --query Command.CommandId --output text)
st=Pending
for _ in $(seq 1 60); do
  sleep 10
  st=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$st" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardOutputContent --output text | grep -E '^(qa_trip_payments: |trip |  )' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-trip-payments.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-trip-payments.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-trip-payments.err | tail -1 || true
echo "qa_trip_payments: $st"
[ "$st" = "Success" ]
