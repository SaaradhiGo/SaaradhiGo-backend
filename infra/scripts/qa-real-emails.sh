#!/usr/bin/env bash
# Send the test inbox the real emails of the chosen flows on QA, for .github/workflows/qa-ops.yml.
# Prints only the command's one line per flow (name, user id, sent/skipped), never an address.
#   usage: qa-real-emails.sh <region> <all|flow,flow>
set -euo pipefail
REGION="$1"
FLOWS="${2:-all}"
[[ "$FLOWS" =~ ^[a-z_,]+$ ]] || { echo "::error::flows must be 'all' or comma-separated flow names"; exit 2; }
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_real_emails --flows=$FLOWS\"]}"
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
  --query StandardOutputContent --output text \
  | grep -E '^(verify_email|password_changed|password_reset|receipt_in|receipt_us): user ' || true
# Our own refusals (CommandError) and a missing command carry no address; show only those.
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-real-emails.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-real-emails.err || true
# Any other failure: the exception class name only (its message could hold an address).
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-real-emails.err | tail -1 || true
echo "qa_real_emails $FLOWS: $st"
[ "$st" = "Success" ]
