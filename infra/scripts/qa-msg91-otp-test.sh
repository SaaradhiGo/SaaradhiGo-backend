#!/usr/bin/env bash
# ONE real India OTP from QA through MSG91 (template SaaradhiGo_OTP, sender SARDGO), for .github/workflows/qa-ops.yml.
# The number is the first +91 entry of the QA phone allowlist (secret QA_SMS_ALLOWLIST, env ALLOWLIST); it is
# never printed, and nor is the code. Prints: the public OTP request's HTTP status, the worker's send outcome
# (MSG91 request id or the refusal reason), then MSG91's own delivery status for that request when its report
# API answers. Every digit run of 8+ is masked before printing.
#   usage: qa-msg91-otp-test.sh <region>
set -euo pipefail
REGION="$1"
mask() { sed -E 's/[0-9]{8,}/<masked>/g'; }
phone=$(tr ',' '\n' <<<"${ALLOWLIST:-}" | tr -d ' \r' | grep -E '^\+91[0-9]{10}$' | head -1 || true)
[ -n "$phone" ] || { echo "::error::QA_SMS_ALLOWLIST holds no +91 number"; exit 1; }
# Actions logs are public: mask the number (with and without + and 91) before anything else runs.
echo "::add-mask::$phone"; echo "::add-mask::${phone#+}"; echo "::add-mask::${phone#+91}"

code=$(jq -n --arg p "$phone" '{phone_number: $p, role: "rider"}' | curl -sS -o /tmp/otp.json -w '%{http_code}' \
  -H 'Content-Type: application/json' --data @- https://api.qa.saaradhigo.com/api/v1/auth/otp/)
echo "msg91_otp_test: OTP request HTTP $code ($(jq -r '.status // "?"' /tmp/otp.json 2>/dev/null || echo '?'))"
[ "$code" = 200 ] || { jq -r '.error.code // empty' /tmp/otp.json 2>/dev/null | mask; exit 1; }

id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
sleep 30
# The worker's task result line carries the MSG91 request id; the refusal lines carry a reason, never a number.
grep_cmd="docker compose logs --no-color --since 5m worker 2>&1 | grep -E \\\"send_otp_via_sns.*succeeded|otp_send_terminal|otp_send_failure|sms_blocked|MSG91\\\" | tail -5 || true"
params="{\"commands\":[\"cd /opt/saaradhigo\",\"$grep_cmd\"]}"
cmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
  --parameters "$params" --timeout-seconds 120 --query Command.CommandId --output text)
aws ssm wait command-executed --region "$REGION" --command-id "$cmd" --instance-id "$id" || true
out=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardOutputContent --output text || true)
echo "$out" | grep -oE "succeeded in [0-9.]+s: \{'success': True, 'message_id': '[^']*'\}|otp_send_[a-z]+ .*|sms_blocked .*|MSG91[^\"]*" \
  | sed -E 's/^.*(succeeded)/\1/' | mask | sed 's/^/msg91_otp_test: worker /' || true
rid=$(echo "$out" | grep -oE "'message_id': '[^']+'" | tail -1 | cut -d"'" -f4 || true)
[ -n "$rid" ] || { echo "msg91_otp_test: no MSG91 request id in the worker log; delivered: unknown"; exit 1; }

# MSG91's delivery report for that request id (statuses only). Delivery reports can lag a minute or two.
for _ in 1 2 3 4 5 6; do
  sleep 20
  rc=$(curl -sS -o /tmp/rep.json -w '%{http_code}' -H "authkey: $MSG91_AUTH_KEY" \
    "https://control.msg91.com/api/v5/report/logs/p/sms?startDate=$(date -u +%F)&endDate=$(date -u +%F)" || echo 000)
  st=$(jq -r --arg r "$rid" '[.. | objects | select(any(.[]?; tostring == $r))
        | (.status // .deliveryStatus // .description // .report_status // empty) | tostring] | unique | join(",")' \
        /tmp/rep.json 2>/dev/null || true)
  [ -n "$st" ] && break
done
echo "msg91_otp_test: MSG91 report HTTP $rc, status for this request: ${st:-not listed}" | mask
