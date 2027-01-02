#!/usr/bin/env bash
# Round 22 QA test data, for .github/workflows/qa-ops.yml. Runs one of four QA-only commands on the QA
# server and prints only their own lines (ids, classes, dates, counts).
#   usage: qa-round22-data.sh <region> tester_vehicle <IN|US> <class>[@<driver id>]
#          qa-round22-data.sh <region> tester_doc_expiry <IN|US> <days | YYYY-MM-DD to restore>
#          qa-round22-data.sh <region> email_rider_unverified - <qa.*@saaradhigo.test rider>
#          qa-round22-data.sh <region> us_fleet_driver
#            needs $QA_US_FLEET_PASSWORD (masked); written once to SSM as a SecureString, then QA is
#            redeployed so the server has it. Never printed.
set -euo pipefail
REGION="$1"; WHAT="$2"; COUNTRY="${3:-}"; VALUE="${4:-}"
PREFIX=/saaradhigo/qa/backend
# value@<driver id> picks one tester when more than one matches (e.g. bike@236).
DRIVER_ARG=""
if [[ "$VALUE" =~ ^([A-Za-z0-9-]+)@([0-9]{1,9})$ && "$WHAT" != email_rider_unverified ]]; then
  VALUE="${BASH_REMATCH[1]}"; DRIVER_ARG="--driver-id ${BASH_REMATCH[2]}"
fi
case "$WHAT" in
  tester_vehicle)
    [[ "$COUNTRY" =~ ^(IN|US)$ && "$VALUE" =~ ^(auto|bike|mini|sedan|suv|standard|xl)$ ]] \
      || { echo "::error::country IN|US and class auto|bike|mini|sedan|suv|standard|xl"; exit 1; }
    name=qa_tester_vehicle; run="python manage.py qa_tester_vehicle --country $COUNTRY --vehicle-class $VALUE $DRIVER_ARG" ;;
  tester_doc_expiry)
    [[ "$COUNTRY" =~ ^(IN|US)$ ]] || { echo "::error::country IN|US"; exit 1; }
    if [[ "$VALUE" =~ ^[0-9]{1,2}$ ]]; then arg="--days $VALUE"
    elif [[ "$VALUE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then arg="--restore $VALUE"
    else echo "::error::days (1-60) or YYYY-MM-DD"; exit 1; fi
    name=qa_tester_doc_expiry; run="python manage.py qa_tester_doc_expiry --country $COUNTRY $arg $DRIVER_ARG" ;;
  email_rider_unverified)
    [[ "$VALUE" =~ ^qa\.[a-z0-9.-]+@saaradhigo\.test$ ]] || { echo "::error::a qa.*@saaradhigo.test rider"; exit 1; }
    name=qa_email_rider_unverified; run="python manage.py qa_email_rider_unverified --email $VALUE" ;;
  us_fleet_driver)
    [ -n "${QA_US_FLEET_PASSWORD:-}" ] || { echo "::error::QA_US_FLEET_PASSWORD is not set"; exit 1; }
    if ! aws ssm get-parameter --region "$REGION" --name "$PREFIX/QA_US_FLEET_PASSWORD" >/dev/null 2>&1; then
      aws ssm put-parameter --region "$REGION" --name "$PREFIX/QA_US_FLEET_PASSWORD" --type SecureString \
        --value "$QA_US_FLEET_PASSWORD" >/dev/null 2>/tmp/qa-r22-put.err \
        || { grep -oE '[A-Za-z]+Exception' /tmp/qa-r22-put.err | head -1; exit 1; }
      echo "QA_US_FLEET_PASSWORD written (SecureString); redeploying QA"
      "$(dirname "$0")/qa-deploy.sh" "$REGION"
    fi
    name=qa_us_fleet_driver; run="python manage.py qa_us_fleet_driver" ;;
  *) echo "::error::unknown $WHAT"; exit 1 ;;
esac
full="docker compose run --rm --no-deps backend $run"
id=$(aws ec2 describe-instances --region "$REGION" \
  --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)
[ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"$full\"]}"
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
  --query StandardOutputContent --output text | grep -E "^$name: " || true
aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
  --query StandardErrorContent --output text > /tmp/qa-r22.err || true
grep -E '^(CommandError|Unknown command)' /tmp/qa-r22.err || true
grep -oE '^[A-Za-z_.]+(Error|Exception)' /tmp/qa-r22.err | tail -1 || true
echo "$name: $st"
[ "$st" = "Success" ]
