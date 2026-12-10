#!/bin/bash
# Nightly (systemd timer, user data): dump the QA database to S3, encrypted; the bucket keeps each
# dump 7 days. The metric marks success; the db-backup alarm fires after a day without one.
set -euo pipefail
# shellcheck source=/dev/null
source /opt/saaradhigo/qa.conf # REGION, PREFIX, BACKUP_BUCKET
cd /opt/saaradhigo
KEY="daily/$(date -u +%Y-%m-%d).dump"
# shellcheck disable=SC2016 # expanded inside the container
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  | aws s3 cp - "s3://$BACKUP_BUCKET/$KEY" --region "$REGION" --sse AES256
aws cloudwatch put-metric-data --region "$REGION" --namespace SaaradhiGo/QA \
  --metric-name DbBackupSucceeded --value 1
echo "QA database dumped to s3://$BACKUP_BUCKET/$KEY"
