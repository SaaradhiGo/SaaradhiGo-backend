#!/usr/bin/env bash
# Release check 1/4, smoke: the public surface answers after a release. Read-only; no sign-in, no
# writes, nothing personal printed (status codes, the commit and counts only).
#   usage: release-smoke.sh <api origin> <web origin> <admin origin> [expected commit]
#   e.g.   release-smoke.sh https://api.qa.saaradhigo.com https://www.qa.saaradhigo.com https://admin.qa.saaradhigo.com
set -uo pipefail
API="${1:?api origin}"; WEB="${2:?web origin}"; ADMIN="${3:?admin origin}"; EXPECT="${4:-}"
FAIL=0
check() { # name, expected status, curl args...
  local name="$1" want="$2"; shift 2
  local got
  got=$(curl -s -o /tmp/smoke.body -w '%{http_code}' --max-time 20 --retry 2 --retry-all-errors "$@" || echo 000)
  if [ "$got" = "$want" ]; then echo "ok   $name ($got)"; else echo "FAIL $name (got $got, want $want)"; FAIL=1; fi
}

check "api healthz" 200 "$API/healthz"
check "api version" 200 "$API/version"
REV=$(jq -r '.revision // empty' /tmp/smoke.body 2>/dev/null)
echo "     revision ${REV:0:7}"
if [ -n "$EXPECT" ] && [ "${REV:0:7}" != "${EXPECT:0:7}" ]; then echo "FAIL api runs ${REV:0:7}, expected ${EXPECT:0:7}"; FAIL=1; fi
check "markets list" 200 "$API/api/v1/markets/"
echo "     markets $(jq -r '[.markets[]?.code] | join(",")' /tmp/smoke.body 2>/dev/null)"
check "app-config IN" 200 "$API/api/v1/app-config/?country=IN"
check "app-config US" 200 "$API/api/v1/app-config/?country=US"
# A Hyderabad quote (HITEC City -> Gachibowli): the fare engine and the class list answer.
check "fare quote IN" 200 -X POST -H 'Content-Type: application/json' "$API/api/v1/ride/estimate-fare/" \
  -d '{"pickup_lat":17.4435,"pickup_long":78.3772,"destination_lat":17.4401,"destination_long":78.3489,"distance_km":4.2,"duration_min":14,"vehicle_type":"auto"}'
FARE=$(jq -r '(.data // .).estimated_fare // empty' /tmp/smoke.body 2>/dev/null)
if [ -n "$FARE" ]; then echo "     auto fare quoted"; else echo "FAIL fare quote has no estimated_fare"; FAIL=1; fi
check "web home" 200 -L "$WEB/"
check "admin sign-in page" 200 -L "$ADMIN/ops/login"
rm -f /tmp/smoke.body
[ "$FAIL" = 0 ] && echo "smoke: passed" || echo "smoke: FAILED"
exit "$FAIL"
