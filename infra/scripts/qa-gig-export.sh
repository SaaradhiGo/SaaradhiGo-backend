#!/usr/bin/env bash
# Gig-worker export dry run on the QA server, for .github/workflows/qa-ops.yml.
# Prints only the `gig export:` lines (period, counts, column names): never a row, name or number.
#   usage: qa-gig-export.sh <region> [period]
set -euo pipefail
REGION="$1"
PERIOD="${2:-}"
[[ "$PERIOD" =~ ^([0-9]{4}-(Q[1-4]|W(0[1-9]|[1-4][0-9]|5[0-3])|0[1-9]|1[0-2]))?$ ]] || { echo "::error::period must be like 2026-W51, 2026-Q4 or 2026-11"; exit 2; }
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
arg=""
[ -n "$PERIOD" ] && arg=" --period=$PERIOD"
# The period was checked above, so it needs no quoting inside the JSON or the shell.
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py export_gig_workers --dry-run$arg\"]}"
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
  --query StandardOutputContent --output text | grep -E '^gig export: ' || true
echo "gig export dry run: $st"
[ "$st" = "Success" ]
