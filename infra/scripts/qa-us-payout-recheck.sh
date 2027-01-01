#!/usr/bin/env bash
# Run the daily US payout re-check with Stripe now on QA, for .github/workflows/qa-ops.yml.
# Prints only the command's one count line; counts only.
#   usage: qa-us-payout-recheck.sh <region>
set -euo pipefail
REGION="$1"
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params='{"commands":["set -e","cd /opt/saaradhigo","docker compose run --rm --no-deps backend python manage.py us_payout_recheck"]}'
cmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
  --parameters "$params" --timeout-seconds 900 --query Command.CommandId --output text)
st=Pending
for _ in $(seq 1 90); do
  sleep 10
  st=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$st" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardOutputContent --output text | grep -E '^us_payout_recheck: ' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-us-payout-recheck.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-us-payout-recheck.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-us-payout-recheck.err | tail -1 || true
echo "us_payout_recheck: $st"
[ "$st" = "Success" ]
