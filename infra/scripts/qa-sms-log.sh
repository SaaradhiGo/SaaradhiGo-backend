#!/usr/bin/env bash
# Read-only: SMS outcome lines in QA's CloudWatch logs (/saaradhigo/qa): which kind of SMS was sent,
# blocked (not on the QA test allowlist), refused by the provider, or missing its DLT template.
# Only the lines' own words are printed, with every run of 4+ digits masked, so no number shows.
#   usage: qa-sms-log.sh <region> [minutes, 1-720]
set -euo pipefail
REGION="${1:?region}"; MINUTES="${2:-60}"
[[ "$MINUTES" =~ ^[0-9]{1,3}$ ]] && [ "$MINUTES" -ge 1 ] && [ "$MINUTES" -le 720 ] || { echo "minutes must be 1-720"; exit 2; }
START=$(( ($(date +%s) - MINUTES * 60) * 1000 ))
aws logs filter-log-events --region "$REGION" --log-group-name /saaradhigo/qa --start-time "$START" \
  --filter-pattern '?passenger_sms ?sms_blocked ?sms_sent ?otp_send_terminal ?sms_dlt_template_missing ?"OTP sent successfully"' \
  --query 'events[].[timestamp,message]' --output json > /tmp/sms.json
python3 - <<'PY'
import datetime, json, re
events = json.load(open('/tmp/sms.json'))
keep = re.compile(r'(passenger_sms \S+ trip=\S+ kind=\S+|passenger_sms failed trip=\S+|sms_blocked reason=\S+(?: kind=\S+)?'
                  r'|sms_sent provider=\S+ kind=\S+|otp_send_terminal provider=\S+ kind=\S+ reason=.{0,120}'
                  r'|sms_dlt_template_missing kind=\S+|OTP sent successfully(?: kind=\S+)?)')
print(f'{len(events)} SMS log lines in the last window:')
for ts, msg in events[-60:]:
    m = keep.search(msg)
    if not m:
        continue
    when = datetime.datetime.utcfromtimestamp(ts / 1000).strftime('%H:%M:%S UTC')
    print(when, re.sub(r'\d{4,}', '####', m.group(1)))
PY
rm -f /tmp/sms.json
