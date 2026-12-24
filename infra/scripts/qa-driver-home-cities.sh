#!/usr/bin/env bash
# Drivers with no home city: counts (report), or --apply the address/location rule (audited),
# for .github/workflows/qa-ops.yml. Counts only; never personal data.
#   usage: qa-driver-home-cities.sh <region> [report|apply]
set -euo pipefail
REGION="$1"
MODE="${2:-report}"
case "$MODE" in report) EXTRA="" ;; apply) EXTRA=" --apply" ;; *) echo "::error::mode must be report or apply"; exit 1 ;; esac
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py assign_driver_home_cities$EXTRA\"]}"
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
  --query StandardOutputContent --output text | grep -E '^assign_driver_home_cities: ' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-driver-home-cities.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-driver-home-cities.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-driver-home-cities.err | tail -1 || true
echo "assign_driver_home_cities: $st"
[ "$st" = "Success" ]
