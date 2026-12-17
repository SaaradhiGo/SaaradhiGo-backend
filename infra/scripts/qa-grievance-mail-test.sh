#!/usr/bin/env bash
# Send ONE delivery-test email to the grievance officer mailbox (fixed in the command, never an input),
# wait ~120 s, then report "bounced" or "no bounce seen". For .github/workflows/qa-ops.yml.
# The QA server's role sends (the CI role is denied ses:SendEmail); the CI role reads the suppression list.
#   usage: qa-grievance-mail-test.sh <region>
set -euo pipefail
REGION="$1"
ADDRESS="grievanceofficer@saaradhigo.in"  # public; the same constant as the command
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
sleep 120
# A bounce on the QA configuration set lands the address on the account suppression list. Bounces of
# this untracked send are not stored by the backend's webhook (it matches tracked notices only).
if err=$(aws sesv2 get-suppressed-destination --region "$REGION" --email-address "$ADDRESS" \
    --query SuppressedDestination.Reason --output text 2>&1); then
  echo "grievance mail test: bounced (suppression list: $err)"
elif grep -q NotFoundException <<<"$err"; then
  echo "grievance mail test: no bounce seen"
else
  echo "::warning::suppression list could not be read (the QA role lacks ses:GetSuppressedDestination?)"
  echo "grievance mail test: no bounce check possible"
fi
