#!/usr/bin/env bash
# SES tasks for .github/workflows/qa-ops.yml (QA) and deploy.yml job prod-email (SES_DOMAINS set).
# Prints statuses and counts, never an address.
#   usage: [SES_DOMAINS="a b"] qa-ses.sh status|request|samples <region>
set -euo pipefail
TASK="$1"
REGION="$2"
read -r -a DOMAINS <<< "${SES_DOMAINS:-qa.saaradhigo.com saaradhigo.com}"

status() {
  aws sesv2 get-account --region "$REGION" --query \
    '{production_access: ProductionAccessEnabled, sending: SendingEnabled, review: Details.ReviewDetails.Status, case: Details.ReviewDetails.CaseId, max_24h: SendQuota.Max24HourSend}' \
    --output table
  for d in "${DOMAINS[@]}"; do
    aws sesv2 get-email-identity --region "$REGION" --email-identity "$d" --query \
      "{domain: '$d', sending: VerifiedForSendingStatus, dkim: DkimAttributes.Status, mail_from: MailFromAttributes.MailFromDomainStatus}" \
      --output table || echo "$d: no identity yet"
  done
}

request() {
  local state
  state=$(aws sesv2 get-account --region "$REGION" \
    --query '[ProductionAccessEnabled, Details.ReviewDetails.Status]' --output text)
  case "$state" in
    True*) echo "Production access is already on; nothing filed."; return 0 ;;
    *PENDING*) echo "A request is already under review; nothing filed."; return 0 ;;
  esac
  aws sesv2 put-account-details --region "$REGION" \
    --cli-input-json "file://$(dirname "$0")/../email/production-access.json"
  echo "Filed. AWS answers by email and in the SES console; re-run ses_status to see the review state."
  status
}

samples() {
  local id params cmd st
  id=$(aws ec2 describe-instances --region "$REGION" \
    --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
    --query 'Reservations[0].Instances[0].InstanceId' --output text)
  [ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
  local prefix="${SAMPLE_PREFIX:-QA}" keys="${SAMPLE_KEYS:-}"
  [[ "$prefix" =~ ^[A-Za-z0-9]{1,8}$ ]] || { echo "::error::prefix must be 1-8 letters/digits"; exit 2; }
  [[ "$keys" =~ ^[a-z_.,]*$ ]] || { echo "::error::keys must be template keys separated by commas"; exit 2; }
  # deploy.sh rewrites .env from SSM (the allowlist set above) and restarts on the recorded images.
  # Both values were checked above, so they need no quoting inside the JSON or the shell.
  params="{\"commands\":[\"set -e\",\"/opt/saaradhigo/deploy.sh\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py send_email_samples --prefix=$prefix --keys=$keys\"]}"
  cmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
    --parameters "$params" --timeout-seconds 1200 --query Command.CommandId --output text)
  st=Pending
  for _ in $(seq 1 120); do
    sleep 10
    st=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
      --query Status --output text 2>/dev/null || echo Pending)
    case "$st" in Pending|InProgress|Delayed) ;; *) break ;; esac
  done
  aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query '[StandardOutputContent, StandardErrorContent]' --output text \
    | grep -E 'email samples|not sent|rror' | grep -v '@' | tail -40 || true
  echo "email samples: $st"
  [ "$st" = "Success" ]
}

case "$TASK" in
  status) status ;;
  request) request ;;
  samples) samples ;;
  *) echo "unknown task $TASK"; exit 2 ;;
esac
