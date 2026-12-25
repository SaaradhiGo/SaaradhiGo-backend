#!/usr/bin/env bash
# A QA test driver accepts one requested trip through the real accept code, for .github/workflows/qa-ops.yml:
# the phones that were offered the ride see it taken by another driver. Prints ids and counts only.
#   usage: qa-take-offer.sh <region> <trip id | next:<rider user id>>
#   next:<id> waits up to 4 min for that rider's next trip and takes it 6 s after it rings.
set -euo pipefail
REGION="$1"
TRIP="${2:-}"
if [[ "$TRIP" =~ ^[0-9]{1,9}$ ]]; then
  target="--trip $TRIP"
elif [[ "$TRIP" =~ ^next:([0-9]{1,9})$ ]]; then
  target="--next-for-rider ${BASH_REMATCH[1]} --wait 240 --after 6"
else
  echo "::error::trips must be the trip id or next:<rider user id>"; exit 1
fi
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_take_offer $target\"]}"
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
  --query StandardOutputContent --output text | grep -E '^qa_take_offer: ' || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-take-offer.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-take-offer.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-take-offer.err | tail -1 || true
echo "qa_take_offer: $st"
[ "$st" = "Success" ]
