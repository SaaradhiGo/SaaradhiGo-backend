#!/usr/bin/env bash
# Sign-up test numbers on QA, for .github/workflows/qa-ops.yml: add phone:code pairs to TEST_PHONE_NUMBERS and
# redeploy, WITHOUT creating any account, so the apps' "Create account" path can be walked end to end on a
# real phone with a fixed code. Each number is meant to be used up by one sign-up; add fresh ones for the next.
# Reads $QA_SIGNUP_NUMBERS (phone:code, comma-separated; E.164 +91 or +1). Never prints a phone or code.
# usage: <region>
set -euo pipefail
REGION="$1"
PREFIX=/saaradhigo/qa/backend
[ -n "${QA_SIGNUP_NUMBERS:-}" ] || { echo "::error::QA_SIGNUP_NUMBERS is not set"; exit 1; }

declare -A want=()
n=0
IFS=',' read -ra entries <<<"$(tr '\n' ',' <<<"$QA_SIGNUP_NUMBERS")"
for entry in "${entries[@]}"; do
  entry=$(tr -d ' \t\r\n' <<<"$entry")
  [ -n "$entry" ] || continue
  n=$((n + 1))
  IFS=':' read -r phone code extra <<<"$entry"
  if [ -n "${extra:-}" ] || ! [[ "${phone:-}" =~ ^\+(91|1)[0-9]{10}$ ]] || ! [[ "${code:-}" =~ ^[0-9]{6}$ ]]; then
    echo "::error::entry $n: expected phone:code (E.164 +91 or +1 number, 6-digit code)"
    exit 1
  fi
  [ -z "${want[$phone]:-}" ] || { echo "::error::entry $n repeats a phone"; exit 1; }
  want[$phone]="$code"
done
[ "$n" -gt 0 ] || { echo "::error::QA_SIGNUP_NUMBERS holds no entries"; exit 1; }

# Keep every pair already there; a number already present with a different code is an error.
current=$(aws ssm get-parameter --region "$REGION" --name "$PREFIX/TEST_PHONE_NUMBERS" --with-decryption \
  --query Parameter.Value --output text | tr '\n' ',')
ptype=$(aws ssm get-parameter --region "$REGION" --name "$PREFIX/TEST_PHONE_NUMBERS" --query Parameter.Type --output text)
declare -A have=()
merged=""
IFS=',' read -ra pairs <<<"$current"
for pair in "${pairs[@]}"; do
  pair=$(tr -d ' \t\r\n' <<<"$pair")
  [ -n "$pair" ] || continue
  have[${pair%%:*}]="${pair#*:}"
  merged="${merged:+$merged,}$pair"
done
added=0 same=0
for phone in "${!want[@]}"; do
  if [ -n "${have[$phone]:-}" ]; then
    [ "${have[$phone]}" = "${want[$phone]}" ] \
      || { echo "::error::a sign-up number is already in TEST_PHONE_NUMBERS with a different code; nothing written"; exit 1; }
    same=$((same + 1))
  else
    merged="$merged${merged:+,}$phone:${want[$phone]}"
    added=$((added + 1))
  fi
done
echo "TEST_PHONE_NUMBERS: ${#have[@]} entries before, $added sign-up numbers added, $same already there"
if [ "$added" -gt 0 ]; then
  # Same type as before (never delete and recreate: a failed second write would lose every QA test login).
  aws ssm put-parameter --region "$REGION" --name "$PREFIX/TEST_PHONE_NUMBERS" --type "$ptype" \
    --value "$merged" --overwrite >/dev/null 2>/tmp/qa-signup-put.err \
    || { grep -oE '[A-Za-z]+Exception' /tmp/qa-signup-put.err | head -1; exit 1; }
  echo "TEST_PHONE_NUMBERS written ($ptype)"
  "$(dirname "$0")/qa-deploy.sh" "$REGION"
fi
