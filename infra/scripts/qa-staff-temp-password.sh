#!/usr/bin/env bash
# Temporary passwords for QA operator accounts, for .github/workflows/qa-ops.yml (owner, 24 Dec).
# Reads $QA_STAFF_TEMP: entries "user:<id>:<password>" or "new:<email>:<name>:<phone>:<password>", one per
# line. Two-step sign-in is switched on for QA first (ADMIN_MFA_REQUIRED=true, not enforced: only accounts
# with an authenticator, or one pending, are asked). Each password goes to the server through a one-off
# SecureString that is deleted straight after; nothing secret is printed.  usage: <region>
set -euo pipefail
REGION="$1"
PREFIX=/saaradhigo/qa/backend
ONCE=/saaradhigo/qa/once/TEMP_PASSWORD
ACTOR=qa.superadmin@saaradhigo.test
[ -n "${QA_STAFF_TEMP:-}" ] || { echo "::error::QA_STAFF_TEMP is not set"; exit 1; }

id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }

mfa=$(aws ssm get-parameter --region "$REGION" --name "$PREFIX/ADMIN_MFA_REQUIRED" \
  --query Parameter.Value --output text 2>/dev/null || echo missing)
if [ "$mfa" != "true" ]; then
  aws ssm put-parameter --region "$REGION" --name "$PREFIX/ADMIN_MFA_REQUIRED" --type String \
    --value true --overwrite >/dev/null
  echo "ADMIN_MFA_REQUIRED: $mfa -> true; redeploying"
  "$(dirname "$0")/qa-deploy.sh" "$REGION"
else
  echo "ADMIN_MFA_REQUIRED already true"
fi

run_cmd() {  # $1: the command's arguments (no secrets); the password is read on the server from $ONCE
  local inner="set -e; cd /opt/saaradhigo; source /opt/saaradhigo/qa.conf; export QA_TEMP_PASSWORD=\$(aws ssm get-parameter --region \$REGION --name $ONCE --with-decryption --query Parameter.Value --output text); docker compose run --rm --no-deps -e QA_TEMP_PASSWORD backend python manage.py set_temporary_password $1 --actor-email $ACTOR"
  local params cmd st
  params=$(jq -cn --arg c "$inner" '{commands: [$c]}')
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
    --query StandardOutputContent --output text | grep -E '^set_temporary_password: ' || true
  aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query StandardErrorContent --output text | grep -oE '^CommandError: [A-Za-z0-9 ,.;:()_+-]+' | head -2 || true
  echo "entry: $st"
  [ "$st" = "Success" ]
}

# The one-off parameter never outlives this script, even when the job is cancelled or fails.
trap 'aws ssm delete-parameter --region "$REGION" --name "$ONCE" >/dev/null 2>&1 || true' EXIT

fail=0
while IFS= read -r line; do
  line=$(tr -d '\r' <<<"$line")
  [ -n "$line" ] || continue
  IFS=':' read -ra f <<<"$line"
  # Fixed field counts, so a ':' anywhere (a password, a name) is refused, never misread.
  case "${f[0]}:${#f[@]}" in
    user:3)
      uid="${f[1]}" pw="${f[2]}"
      [[ "$uid" =~ ^[0-9]+$ ]] || { echo "::error::user entry needs a numeric id"; fail=1; continue; }
      args="--user-id $uid --reason 'Owner request (24 Dec): temporary console password'" ;;
    new:5)
      email="${f[1]}" name="${f[2]}" phone="${f[3]}" pw="${f[4]}"
      [[ "$email" =~ ^[A-Za-z0-9._+-]+@saaradhigo\.test$ ]] || { echo "::error::new accounts use @saaradhigo.test"; fail=1; continue; }
      [[ "$name" =~ ^[A-Za-z0-9\ .-]{2,60}$ ]] || { echo "::error::name: letters, digits, spaces, . and - only"; fail=1; continue; }
      [[ "$phone" =~ ^\+[0-9]{10,15}$ ]] || { echo "::error::phone: + and 10-15 digits"; fail=1; continue; }
      args="--create $email --name '$name' --phone '$phone' --reason 'Owner request (24 Dec): throwaway QA staff account'" ;;
    *) echo "::error::entries are user:<id>:<password> or new:<email>:<name>:<phone>:<password> (no other ':')"; fail=1; continue ;;
  esac
  [[ "$pw" =~ ^[A-Za-z0-9_-]{16,}$ ]] || { echo "::error::password: 16+ letters, digits, _ or -"; fail=1; continue; }
  aws ssm put-parameter --region "$REGION" --name "$ONCE" --type SecureString --value "$pw" --overwrite >/dev/null
  run_cmd "$args" || fail=1
  aws ssm delete-parameter --region "$REGION" --name "$ONCE" >/dev/null 2>&1 || true
done <<<"$QA_STAFF_TEMP"
exit "$fail"
