#!/usr/bin/env bash
# QA test drivers (Auto and Mini) online near a point for a few minutes, for .github/workflows/qa-ops.yml.
# The command writes Redis presence only and prints ids, classes and counts; never personal data.
#   usage: qa-drivers-nearby.sh <region> <lat> <lng> [minutes, 1-30] [ensure: true|false] [classes: auto,mini,sedan]
set -euo pipefail
REGION="$1"
LAT="${2:-17.4435}"
LNG="${3:-78.3772}"
MINUTES="${4:-10}"
ENSURE="${5:-false}"
CLASSES="${6:-auto,mini,sedan}"
[[ "$CLASSES" =~ ^[a-z]+(,[a-z]+)*$ ]] || { echo "::error::classes must be like auto,mini,sedan"; exit 1; }
[[ "$ENSURE" =~ ^(true|false)$ ]] || { echo "::error::ensure must be true or false"; exit 1; }
EXTRA=""
if [ "$ENSURE" = "true" ]; then EXTRA=" --ensure-vehicles"; fi
num='^-?[0-9]{1,3}(\.[0-9]{1,7})?$'
[[ "$LAT" =~ $num ]] || { echo "::error::lat must be a number such as 17.4435"; exit 1; }
[[ "$LNG" =~ $num ]] || { echo "::error::lng must be a number such as 78.3772"; exit 1; }
[[ "$MINUTES" =~ ^[0-9]{1,2}$ ]] && [ "$MINUTES" -ge 1 ] && [ "$MINUTES" -le 30 ] \
  || { echo "::error::minutes must be 1-30"; exit 1; }
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_drivers_nearby --lat $LAT --lng $LNG --minutes $MINUTES --classes $CLASSES$EXTRA\"]}"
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
  --query StandardOutputContent --output text | grep -E '^(qa_drivers_nearby: |driver )' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-drivers-nearby.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-drivers-nearby.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-drivers-nearby.err | tail -1 || true
echo "qa_drivers_nearby: $st"
[ "$st" = "Success" ]
