#!/usr/bin/env bash
# Release check 2/4, restore drill (QA): restore the newest nightly dump from the backup bucket into
# a scratch database next to the live one, compare it table by table with the live database, then
# drop the scratch database. The live database and the running app are never touched.
# Prints table counts, row-count differences and timings only; never row contents.
#   usage: release-restore-drill.sh <region>
# Production restores an RDS snapshot instead (docs: saaradhigo-internal-docs/docs/prod-release-checks.md).
set -euo pipefail
REGION="${1:?region}"
ID=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$ID" ] && [ "$ID" != "None" ] || { echo "::error::No running QA server"; exit 1; }

# Runs on the server. A dump can be up to a day older than live: tables may differ by the rows
# written since, so the drill fails only on a missing table, an empty restore or a pg_restore error.
read -r -d '' REMOTE <<'SH' || true
set -euo pipefail
source /opt/saaradhigo/qa.conf
cd /opt/saaradhigo
KEY=$(aws s3api list-objects-v2 --region "$REGION" --bucket "$BACKUP_BUCKET" --prefix daily/ \
  --query 'sort_by(Contents,&LastModified)[-1].Key' --output text)
[ -n "$KEY" ] && [ "$KEY" != "None" ] || { echo "drill: no nightly dump in the bucket"; exit 1; }
SIZE=$(aws s3api head-object --region "$REGION" --bucket "$BACKUP_BUCKET" --key "$KEY" --query ContentLength --output text)
FREE=$(df --output=avail -B1 / | tail -1)
[ "$FREE" -gt $((SIZE * 6)) ] || { echo "drill: not enough disk for a scratch copy (dump $SIZE B, free $FREE B)"; exit 1; }
echo "drill: dump $KEY ($((SIZE / 1024 / 1024)) MiB)"
PSQL='psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -At'
docker compose exec -T postgres sh -c "$PSQL -d postgres -c 'DROP DATABASE IF EXISTS restore_drill' -c 'CREATE DATABASE restore_drill'" >/dev/null
START=$(date +%s)
aws s3 cp "s3://$BACKUP_BUCKET/$KEY" - --region "$REGION" --only-show-errors \
  | docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d restore_drill --no-owner --no-acl --exit-on-error'
echo "drill: restored in $(( $(date +%s) - START )) s"
COUNTS="SELECT relname || ' ' || n FROM (SELECT c.relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM public.%I', c.relname), false, true, '')))[1]::text::bigint AS n FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = 'public' AND c.relkind = 'r') t ORDER BY 1"
docker compose exec -T postgres sh -c "$PSQL -d \"\$POSTGRES_DB\" -c \"$COUNTS\"" > /tmp/live.txt
docker compose exec -T postgres sh -c "$PSQL -d restore_drill -c \"$COUNTS\"" > /tmp/drill.txt
LIVE_T=$(wc -l < /tmp/live.txt); DRILL_T=$(wc -l < /tmp/drill.txt)
DRILL_ROWS=$(awk '{s += $2} END {print s + 0}' /tmp/drill.txt)
LIVE_ROWS=$(awk '{s += $2} END {print s + 0}' /tmp/live.txt)
MISSING=$(join -v1 <(cut -d' ' -f1 /tmp/live.txt) <(cut -d' ' -f1 /tmp/drill.txt) | wc -l)
LAST_LIVE=$(docker compose exec -T postgres sh -c "$PSQL -d \"\$POSTGRES_DB\" -c \"SELECT app || '.' || name FROM django_migrations ORDER BY id DESC LIMIT 1\"")
LAST_DRILL=$(docker compose exec -T postgres sh -c "$PSQL -d restore_drill -c \"SELECT app || '.' || name FROM django_migrations ORDER BY id DESC LIMIT 1\"")
echo "drill: tables live $LIVE_T, restored $DRILL_T, missing $MISSING; rows live $LIVE_ROWS, restored $DRILL_ROWS"
echo "drill: newest migration live $LAST_LIVE, restored $LAST_DRILL"
docker compose exec -T postgres sh -c "$PSQL -d postgres -c 'DROP DATABASE restore_drill'" >/dev/null
rm -f /tmp/live.txt /tmp/drill.txt
echo "drill: scratch database dropped"
# Tables created by a migration newer than the dump are expected to be missing from it.
if [ "$DRILL_ROWS" -eq 0 ]; then echo "drill: FAILED (empty restore)"; exit 1; fi
if [ "$MISSING" -gt 0 ] && [ "$LAST_LIVE" = "$LAST_DRILL" ]; then echo "drill: FAILED ($MISSING tables missing)"; exit 1; fi
echo "drill: passed"
SH

# Run Command's shell is sh; the drill needs bash (process substitution), so it ships base64-encoded.
B64=$(printf '%s\n' "$REMOTE" | base64 -w0)
PARAMS=$(jq -n --arg b "$B64" '{commands: ["echo \($b) | base64 -d > /tmp/restore-drill.sh; bash /tmp/restore-drill.sh; rc=$?; rm -f /tmp/restore-drill.sh; exit $rc"]}')
CMD=$(aws ssm send-command --region "$REGION" --instance-ids "$ID" --document-name AWS-RunShellScript \
  --parameters "$PARAMS" --timeout-seconds 1800 --query Command.CommandId --output text)
STATUS=Pending
for _ in $(seq 1 180); do
  sleep 10
  STATUS=$(aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
    --query Status --output text 2>/dev/null || echo Pending)
  case "$STATUS" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
  --query StandardOutputContent --output text | grep '^drill:' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$ID" \
  --query StandardErrorContent --output text | grep -iE 'error|fatal' | head -5 || true
echo "restore drill: $STATUS"
[ "$STATUS" = "Success" ]
