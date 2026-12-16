#!/usr/bin/env bash
# Send a QA test push to up to 5 user ids, for .github/workflows/qa-ops.yml.
# Prints only the command's outcome lines (id, role, outcome), never a token.
#   usage: qa-push-test.sh <region> <comma-separated user ids>
set -euo pipefail
REGION="$1"
USERS="$2"
[[ "$USERS" =~ ^[0-9]+(,[0-9]+){0,4}$ ]] || { echo "::error::users must be 1-5 comma-separated ids"; exit 2; }
ARG="--user-id $(tr ',' ' ' <<<"$USERS")"
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_push_test $ARG\"]}"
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
  --query StandardOutputContent --output text | grep -E '^qa_push_test: ' || true
# Our own refusals (CommandError) and a missing command carry no address; show only those.
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-push-test.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-push-test.err || true
# Any other failure: the exception class name only (its message could hold a token).
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-push-test.err | tail -1 || true
echo "qa_push_test: $st"
[ "$st" = "Success" ]
