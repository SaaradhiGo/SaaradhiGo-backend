#!/usr/bin/env bash
# Run the QA server's deploy.sh (migrate, then compose up with the digests recorded in SSM) through
# SSM Run Command, then add new permissions to the built-in roles; fail if either fails.  usage: qa-deploy.sh <region>
set -euo pipefail
REGION="$1"
ID=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
if [ "$ID" = "None" ] || [ -z "$ID" ]; then
  echo "::error::No running QA server (apply infra/qa first)"
  exit 1
fi
# After the deploy: re-run the photo move (photos written by old containers during the deploy window;
# idempotent, never fails the deploy), then prune images, keeping what runs plus one rollback per repository (qa-prune-images.sh).
PARAMS=$(jq -n --rawfile prune "$(dirname "$0")/qa-prune-images.sh" '{commands: ["set -e",
  "/opt/saaradhigo/deploy.sh", "cd /opt/saaradhigo",
  "if [ -f .env ]; then docker compose run --rm --no-deps backend python manage.py sync_role_permissions; fi",
  "if [ -f .env ]; then docker compose run --rm --no-deps backend python manage.py move_photos_private || echo move_photos_private failed, re-run the qa-ops task; fi",
  $prune]}')
CMD=$(aws ssm send-command --region "$REGION" --instance-ids "$ID" --document-name AWS-RunShellScript \
  --parameters "$PARAMS" \
  --timeout-seconds 1200 \
  --query Command.CommandId --output text)
# `aws ssm wait` gives up after 100 s; a migration can take longer.
STATUS=Pending
for _ in $(seq 1 120); do
  sleep 10
  STATUS=$(aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$STATUS" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
# Stdout and stderr apart: docker's progress on stderr would push migrate and role-sync lines out of a joint tail.
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
  --query StandardOutputContent --output text | grep -vE '^\s*$' | tail -40  || true
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
  --query StandardErrorContent --output text | grep -E 'role sync|rror' | tail -20 || true
echo "QA deploy: $STATUS"
[ "$STATUS" = "Success" ]
