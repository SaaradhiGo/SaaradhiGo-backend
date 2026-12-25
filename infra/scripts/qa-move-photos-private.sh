#!/usr/bin/env bash
# Profile and vehicle photos still in the public bucket move to the private one (idempotent),
# for .github/workflows/qa-ops.yml. Counts only; never names or keys.
#   usage: qa-move-photos-private.sh <region>
set -euo pipefail
REGION="$1"
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py move_photos_private\"]}"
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
  --query StandardOutputContent --output text | grep -E '^move_photos_private ' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-move-photos-private.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-move-photos-private.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-move-photos-private.err | tail -1 || true
echo "move_photos_private: $st"
[ "$st" = "Success" ]
