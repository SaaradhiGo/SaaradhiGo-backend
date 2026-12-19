#!/usr/bin/env bash
# The Play testers' accounts on QA, for .github/workflows/qa-ops.yml: add their phone:code pairs to TEST_PHONE_NUMBERS,
# write QA_TESTER_LOGINS (role:country:phone, no codes), redeploy so the server loads both, then run qa_tester_accounts.
# Reads $QA_TESTER_LOGINS (role:country:phone:code, comma-separated). Never prints a phone, code or email.  usage: <region>
set -euo pipefail
REGION="$1"
PREFIX=/saaradhigo/qa/backend
[ -n "${QA_TESTER_LOGINS:-}" ] || { echo "::error::QA_TESTER_LOGINS is not set"; exit 1; }

declare -A want=()
logins=""
n=0
IFS=',' read -ra entries <<<"$(tr '\n' ',' <<<"$QA_TESTER_LOGINS")"
for entry in "${entries[@]}"; do
  entry=$(tr -d ' \t\r\n' <<<"$entry")
  [ -n "$entry" ] || continue
  n=$((n + 1))
  IFS=':' read -r role country phone code extra <<<"$entry"
  case "${country:-}" in IN) re='^\+91[0-9]{10}$' ;; US) re='^\+1[0-9]{10}$' ;; *) re='^$' ;; esac
  if ! [[ "${role:-}" =~ ^(rider|driver)$ ]] || [ -n "${extra:-}" ] || ! [[ "${phone:-}" =~ $re ]] \
    || ! [[ "${code:-}" =~ ^[0-9]{4,8}$ ]]; then
    echo "::error::entry $n: expected role:country:phone:code (rider|driver, IN|US, E.164 phone, 4-8 digit code)"
    exit 1
  fi
  [ -z "${want[$phone]:-}" ] || { echo "::error::entry $n repeats a phone"; exit 1; }
  want[$phone]="$code"
  logins="${logins:+$logins,}$role:$country:$phone"
  echo "entry $n: role=$role country=$country"
done
[ "$n" -gt 0 ] || { echo "::error::QA_TESTER_LOGINS holds no entries"; exit 1; }

id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }

# Run qa_tester_accounts on the server (extra args: --check); only its own summary lines are shown.
# The server reads QA_TESTER_LOGINS from SSM itself, so the check also works before any redeploy.
run_cmd() {
  local inner="set -e; cd /opt/saaradhigo; source /opt/saaradhigo/qa.conf; export QA_TESTER_LOGINS=\$(aws ssm get-parameter --region \$REGION --name $PREFIX/QA_TESTER_LOGINS --with-decryption --query Parameter.Value --output text); docker compose run --rm --no-deps -e QA_TESTER_LOGINS backend python manage.py qa_tester_accounts $1"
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
    --query StandardOutputContent --output text | grep -E '^(qa_tester_accounts: |account [0-9-]+ role=)' || true
  aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
    --query StandardErrorContent --output text > /tmp/qa-tester-accounts.err || true
  grep -oE '^(CommandError: [A-Za-z0-9 ,.;()_|\[\]-]+|Unknown command.*)' /tmp/qa-tester-accounts.err | head -3 || true
  grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-tester-accounts.err | tail -1 || true
  echo "qa_tester_accounts ${1:-create}: $st"
  [ "$st" = "Success" ]
}

# (1) QA_TESTER_LOGINS: roles, countries and phones only (no codes), so the server can check them.
aws ssm put-parameter --region "$REGION" --name "$PREFIX/QA_TESTER_LOGINS" --type SecureString \
  --value "$logins" --overwrite >/dev/null
echo "QA_TESTER_LOGINS written ($n entries)"

# (2) Before any fixed code is switched on: refuse if a tester phone belongs to somebody else's account.
run_cmd --check || { echo "::error::ownership check failed; TEST_PHONE_NUMBERS was not changed"; exit 1; }

# (3) TEST_PHONE_NUMBERS: keep every pair already there; a tester phone with a different code is an error.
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
      || { echo "::error::a tester phone is already in TEST_PHONE_NUMBERS with a different code; nothing written"; exit 1; }
    same=$((same + 1))
  else
    merged="$merged${merged:+,}$phone:${want[$phone]}"
    added=$((added + 1))
  fi
done
echo "TEST_PHONE_NUMBERS: ${#have[@]} entries before, $added added, $same already there"
if [ "$added" -gt 0 ]; then
  # Same type as before (never delete and recreate: a failed second write would lose every QA test login).
  aws ssm put-parameter --region "$REGION" --name "$PREFIX/TEST_PHONE_NUMBERS" --type "$ptype" \
    --value "$merged" --overwrite >/dev/null 2>/tmp/qa-testers-put.err \
    || { grep -oE '[A-Za-z]+Exception' /tmp/qa-testers-put.err | head -1; exit 1; }
  echo "TEST_PHONE_NUMBERS written ($ptype)"
fi

# (4) Redeploy so the server's environment has both.
"$(dirname "$0")/qa-deploy.sh" "$REGION"

# (5) Create the accounts (create-only; existing tester accounts are reported, never changed).
run_cmd ""
