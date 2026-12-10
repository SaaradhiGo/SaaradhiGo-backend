#!/bin/bash
# Replace the QA database with a dump from the backup bucket, then redeploy (which migrates):
#   db-restore.sh daily/2026-12-10.dump     or     db-restore.sh import/railway-qa.dump
set -euo pipefail
# shellcheck source=/dev/null
source /opt/saaradhigo/qa.conf # REGION, PREFIX, BACKUP_BUCKET
KEY=${1:?usage: db-restore.sh <key in the backup bucket>}
cd /opt/saaradhigo
docker compose stop backend worker
# shellcheck disable=SC2016 # expanded inside the container
aws s3 cp "s3://$BACKUP_BUCKET/$KEY" - --region "$REGION" \
  | docker compose exec -T postgres sh -c \
    'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-acl'
/opt/saaradhigo/deploy.sh
echo "QA database restored from s3://$BACKUP_BUCKET/$KEY"
