#!/bin/bash
# Run at boot and by CI (SSM Run Command) after a new image digest is recorded: refresh the
# configuration from SSM, migrate with the new backend image, then (re)start the stack.
set -euo pipefail
# shellcheck source=/dev/null
source /opt/saaradhigo/qa.conf # REGION, PREFIX, BACKUP_BUCKET (written by user data)
umask 077
# Compose env files, one KEY="value" per line: backslashes, quotes and $ are escaped and newlines
# written as \n, so multi-line values and values containing $ arrive unchanged.
for kind in backend web; do
  aws ssm get-parameters-by-path --region "$REGION" --path "$PREFIX/$kind/" --with-decryption --recursive \
    --query 'Parameters[*].{n:Name,v:Value}' --output json \
    | jq -r '.[] | (.n | split("/") | last) as $k
        | (.v | gsub("\\\\"; "\\\\") | gsub("\""; "\\\"") | gsub("\\$"; "\\$") | gsub("\n"; "\\n")) as $v
        | "\($k)=\"\($v)\""' > "/etc/saaradhigo/$kind.env"
done
# The Postgres container gets the same name, user and password the app connects with (the values
# keep their quotes, which compose removes in both files).
env_value() { grep -m1 "^$1=" /etc/saaradhigo/backend.env | cut -d= -f2-; }
printf 'POSTGRES_DB=%s\nPOSTGRES_USER=%s\nPOSTGRES_PASSWORD=%s\n' \
  "$(env_value DB_NAME)" "$(env_value DB_USER)" "$(env_value DB_PASSWORD)" > /etc/saaradhigo/db.env
# AUDIT section 18 #3: migrations and the app role's grants run as the owner (owner.env, the compose
# `migrate` service); once DB_APP_PASSWORD exists the backend and worker never get the owner's password.
{ cat /etc/saaradhigo/backend.env; echo 'DB_CONNECT_AS="owner"'; } > /etc/saaradhigo/owner.env
if grep -q '^DB_APP_PASSWORD=' /etc/saaradhigo/backend.env; then
  grep -v '^DB_PASSWORD=' /etc/saaradhigo/backend.env > /etc/saaradhigo/backend.env.new
  mv /etc/saaradhigo/backend.env.new /etc/saaradhigo/backend.env
fi

param() { aws ssm get-parameter --region "$REGION" --name "$PREFIX/deploy/$1" --query Parameter.Value --output text 2>/dev/null || true; }
BACKEND_IMAGE=$(param backend_image)
WEB_IMAGE=$(param web_image)
if [ -z "$BACKEND_IMAGE" ]; then
  echo "No backend image recorded yet ($PREFIX/deploy/backend_image); nothing to start."
  exit 0
fi
printf 'BACKEND_IMAGE=%s\nWEB_IMAGE=%s\nAWS_REGION=%s\n' "$BACKEND_IMAGE" "$WEB_IMAGE" "$REGION" > /opt/saaradhigo/.env

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${BACKEND_IMAGE%%/*}"
cd /opt/saaradhigo
SERVICES=(postgres valkey backend worker caddy)
if [ -n "$WEB_IMAGE" ]; then SERVICES+=(web); fi
docker compose pull "${SERVICES[@]}"
docker compose up -d --wait postgres valkey
docker compose run --rm --no-deps migrate python manage.py migrate --noinput
docker compose run --rm --no-deps migrate python manage.py grant_app_db_role
# Phase 3: refuse to start on a database holding another market's rows (DEPLOYMENT_MARKETS).
# As the app role (backend.env), so its grants are proven before the stack restarts on them.
docker compose run --rm --no-deps backend python manage.py check_deployment_markets
docker compose up -d --remove-orphans "${SERVICES[@]}"
docker image prune -af --filter until=168h >/dev/null
