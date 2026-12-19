#!/usr/bin/env bash
# Read-only check before the old Cloudflare R2 QA storage is deleted (18 Dec), for qa-ops.yml:
# the final Railway QA dump in S3 reads end to end, and nothing on AWS QA points at R2.
# Prints sizes, counts and a hash prefix only; never a value, URL or key.
#   usage: qa-r2-check.sh <region>
set -euo pipefail
REGION="$1"
KEY=_archive/railway-qa-final-2026-12-11.dump
aws s3api head-object --region "$REGION" --bucket saaradhigo-qa-kyc --key "$KEY" \
  --query '[ContentLength,ServerSideEncryption,LastModified]' --output text | sed 's/^/dump: /'
aws s3 cp --region "$REGION" "s3://saaradhigo-qa-kyc/$KEY" /tmp/final.dump --only-show-errors
echo "dump magic: $(head -c 5 /tmp/final.dump)  sha256 prefix: $(sha256sum /tmp/final.dump | cut -c1-8)"
if command -v pg_restore >/dev/null; then
  echo "dump lists $(pg_restore -l /tmp/final.dump | grep -c 'TABLE DATA') tables with data"
fi
rm -f /tmp/final.dump

id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
# shellcheck disable=SC2016 # expanded on the server
script='set -uo pipefail
P="cloudflarestorage|r2\.dev|r2\.cloudflare"
cd /opt/saaradhigo
echo "r2check: env files checked: $(ls /etc/saaradhigo/*.env | wc -l)"
for f in /etc/saaradhigo/*.env; do echo "r2check: env file $(basename "$f"): $(grep -Eic "$P" "$f") R2 lines"; done
echo "r2check: running containers checked: $(docker ps -q | wc -l)"
for c in $(docker ps --format "{{.Names}}"); do
  echo "r2check: container $c: $(docker inspect "$c" --format "{{range .Config.Env}}{{println .}}{{end}}" | grep -Eic "$P") R2 env vars"
done
D=$(mktemp)
if docker compose exec -T postgres sh -c "pg_dump -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" --data-only" > "$D"; then
  echo "r2check: database dump OK, $(grep -c "^COPY " "$D") tables, $(wc -c < "$D") bytes"
  echo "r2check: database lines mentioning R2: $(grep -Eic "$P" "$D")"
else
  echo "r2check: DATABASE DUMP FAILED - not proven clean"
fi
rm -f "$D"
echo "r2check: storage endpoint lines in backend.env: $(grep -c "^AWS_S3_ENDPOINT_URL=" /etc/saaradhigo/backend.env)"'
params=$(jq -n --arg s "$script" '{commands: ($s | split("\n"))}')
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
  --query StandardOutputContent --output text | grep -E '^r2check: ' || true
echo "qa_r2_check: $st"
[ "$st" = "Success" ]
