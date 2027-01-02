#!/usr/bin/env bash
# Copy provider keys held as GitHub environment secrets into SSM SecureStrings under <prefix>/backend/.
# Only the names below, only when set; prints names, never values. The next deploy loads them.
#   usage: secrets-to-ssm.sh <ssm-prefix>   e.g. /saaradhigo/qa or /saaradhigo/production
set -euo pipefail
PREFIX="$1"
case "$PREFIX" in /saaradhigo/qa|/saaradhigo/production) ;; *) echo "::error::unexpected prefix"; exit 2 ;; esac
for name in FIREBASE_CREDENTIALS_JSON MSG91_AUTH_KEY RAZORPAY_KEY_ID RAZORPAY_KEY_SECRET RAZORPAY_WEBHOOK_SECRET \
    RAZORPAYX_ACCOUNT_NUMBER RAZORPAYX_WEBHOOK_SECRET \
    TWILIO_ACCOUNT_SID TWILIO_AUTH_TOKEN TWILIO_FROM_NUMBER TWILIO_BLOCKED_FROM_NUMBERS; do
  value="${!name:-}"
  if [ -z "$value" ]; then
    echo "$name: not set in this environment; SSM unchanged"
    continue
  fi
  if [ "$name" = FIREBASE_CREDENTIALS_JSON ]; then
    # One line, and it must be a service-account key.
    value=$(jq -ce 'select(.type == "service_account" and .private_key and .client_email)' <<<"$value") \
      || { echo "::error::$name is not a service-account JSON key"; exit 1; }
    echo "::add-mask::$value"  # the compacted copy differs from the stored secret
    # Round 20 (owner): one Firebase project for rider, driver (Android and iOS) and the backend.
    fb_project=$(jq -r '.project_id // empty' <<<"$value")
    echo "$name: Firebase project ${fb_project:-unknown}"
    [ "$fb_project" = saaradhigo-app ] || echo "::warning::$name is for Firebase project '${fb_project:-unknown}', not saaradhigo-app: pushes to the apps fail"
  fi
  # QA takes Razorpay TEST keys only (a live key there would move real money).
  if [ "$name" = RAZORPAY_KEY_ID ] && [ "$PREFIX" = /saaradhigo/qa ] && [[ "$value" != rzp_test_* ]]; then
    echo "::error::$name on QA must be a rzp_test_ key"; exit 1
  fi
  aws ssm put-parameter --name "$PREFIX/backend/$name" --type SecureString --value "$value" \
    --overwrite >/dev/null
  echo "$name: written to $PREFIX/backend/"
done
