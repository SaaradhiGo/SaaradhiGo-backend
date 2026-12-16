#!/usr/bin/env bash
# Point one QA test rider (IN or US) at the allowlisted test inbox, for .github/workflows/qa-ops.yml.
# Prints only the command's one summary line: ids and a masked old address, never the inbox.
#   usage: qa-receipt-inbox.sh <region> <IN|US>
set -euo pipefail
REGION="$1"
COUNTRY="$2"
[[ "$COUNTRY" =~ ^(IN|US|RESTORE)$ ]] || { echo "::error::country must be IN, US or RESTORE"; exit 2; }
ARG="--country=$COUNTRY"; [ "$COUNTRY" = RESTORE ] && ARG="--restore"
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_receipt_inbox $ARG\"]}"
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
  --query StandardOutputContent --output text | grep -E '^qa_receipt_inbox: ' || true
# Our own refusals (CommandError) and a missing command carry no address; show only those.
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-receipt-inbox.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-receipt-inbox.err || true
# Any other failure: the exception class name only (its message could hold an address).
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-receipt-inbox.err | tail -1 || true
echo "qa_receipt_inbox $COUNTRY: $st"
[ "$st" = "Success" ]
