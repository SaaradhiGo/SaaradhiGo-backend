#!/usr/bin/env bash
# Send ONE delivery-test email to the grievance officer mailbox (fixed in the command, never an input),
# poll the QA backend logs for up to ~5 min, then report bounced / delivered / no bounce seen. For .github/workflows/qa-ops.yml.
# The QA server's role sends (the CI role is denied ses:SendEmail); the CI role reads the suppression list.
#   usage: qa-grievance-mail-test.sh <region>
set -euo pipefail
REGION="$1"
ADDRESS="grievanceofficer@saaradhigo.com"  # public; the same constant as the command
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params='{"commands":["set -e","cd /opt/saaradhigo","docker compose run --rm --no-deps backend python manage.py qa_grievance_mail_test"]}'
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
  --query StandardOutputContent --output text | grep -E '^qa_grievance_mail_test: ' || true
if [ "$st" != "Success" ]; then
  aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query StandardErrorContent --output text | grep -oE '^[A-Za-z_.]+(Error|Exception)' | tail -1 || true
  echo "grievance mail test: send $st"
  exit 1
fi
# The webhook logs one "ses_event" line per Bounce/Complaint/Delivery (id, type, domain only), tracked or not.
mid=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardOutputContent --output text | grep -oE 'message_id=[A-Za-z0-9-]+' | head -1 | cut -d= -f2)
[[ "$mid" =~ ^[A-Za-z0-9-]+$ ]] || { echo "grievance mail test: no message id"; exit 1; }
result="no bounce seen in 5 min"
for _ in $(seq 1 10); do
  sleep 30
  lcmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
    --parameters "{\"commands\":[\"cd /opt/saaradhigo\",\"docker compose logs --no-color --since 15m backend 2>&1 | grep 'ses_event' | grep 'message_id=$mid' | grep -oE 'type=[a-z]+ message_id=[A-Za-z0-9-]+ bounce_type=[A-Za-z-]+' || true\"]}" \
    --query Command.CommandId --output text)
  sleep 8
  lines=$(aws ssm get-command-invocation --region "$REGION" --command-id "$lcmd" --instance-id "$id" \
    --query StandardOutputContent --output text 2>/dev/null || true)
  if grep -q 'type=bounce' <<<"$lines"; then
    result="bounced ($(grep 'type=bounce' <<<"$lines" | head -1 | sed 's/.*bounce_type=//'))"; break
  elif grep -q 'type=complaint' <<<"$lines"; then result="bounced (complaint)"; break
  elif grep -q 'type=delivery' <<<"$lines"; then result="delivered (SES Delivery seen)"
  fi
done
echo "grievance mail test: $result"
# Best-effort extra: the account suppression list (the QA CI role may not be allowed to read it).
if sup=$(aws sesv2 get-suppressed-destination --region "$REGION" --email-address "$ADDRESS" \
    --query SuppressedDestination.Reason --output text 2>&1); then
  echo "suppression list: listed ($sup)"
elif grep -q NotFoundException <<<"$sup"; then echo "suppression list: not listed"
else echo "suppression list: not readable"; fi
