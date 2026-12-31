#!/usr/bin/env bash
# One-time, by Srini, in AWS CloudShell of the MANAGEMENT account 668506406280 (any region):
#   curl -fsSL https://raw.githubusercontent.com/SaaradhiGo/SaaradhiGo-backend/<commit>/infra/bootstrap/new-account.sh | REF=<commit> bash
# REF must be that same full 40-character commit, so the IAM it deploys is exactly what was reviewed.
# It enters SaaradhiGo's own account 965734827269 through OrganizationAccountAccessRole and, in
# ap-south-1: deploys the GitHub OIDC roles (github-oidc.yml, stack saaradhigo-github-deploy); sets up
# SES (saaradhigo.com and saaradhigo.in with Easy DKIM and MAIL FROM mail.<domain>, account
# suppression, topic + configuration set saaradhigo-prod with bounce/complaint/delivery/reject
# events, adopted later by infra/production); files SES production access. Safe to run again.
# It prints role ARNs, the DKIM records for GoDaddy and the SES case. Nothing secret is printed.
set -euo pipefail

MGMT=668506406280
ACCOUNT=965734827269
REGION=ap-south-1
REF="${REF:-}"
[[ "$REF" =~ ^[0-9a-f]{40}$ ]] || { echo "Set REF to the full 40-character commit (see the first lines). Nothing was changed."; exit 1; }
RAW="https://raw.githubusercontent.com/SaaradhiGo/SaaradhiGo-backend/${REF}/infra/bootstrap"
DOMAINS=(saaradhigo.com saaradhigo.in)
NAME=saaradhigo-prod
TAGS=(Key=project,Value=saaradhigo Key=environment,Value=production)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

here=$(aws sts get-caller-identity --query Account --output text)
if [ "$here" != "$MGMT" ]; then
  echo "Run this in CloudShell of the management account $MGMT (this is $here). Nothing was changed."
  exit 1
fi

creds=$(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/OrganizationAccountAccessRole" \
  --role-session-name saaradhigo-bootstrap --query Credentials --output json)
AWS_ACCESS_KEY_ID=$(jq -r .AccessKeyId <<<"$creds")
AWS_SECRET_ACCESS_KEY=$(jq -r .SecretAccessKey <<<"$creds")
AWS_SESSION_TOKEN=$(jq -r .SessionToken <<<"$creds")
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
unset creds
[ "$(aws sts get-caller-identity --query Account --output text)" = "$ACCOUNT" ] || { echo "Not in $ACCOUNT"; exit 1; }
echo "== In SaaradhiGo's account $ACCOUNT, $REGION (files from $REF)"

curl -fsSL "$RAW/github-oidc.yml" -o "$WORK/github-oidc.yml"
curl -fsSL "$RAW/ses-production-access.json" -o "$WORK/access.json"

echo "== 1. GitHub OIDC roles (stack saaradhigo-github-deploy)"
aws cloudformation deploy --stack-name saaradhigo-github-deploy --template-file "$WORK/github-oidc.yml" \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --tags "project=saaradhigo" \
  --parameter-overrides CreateQaRole=false >/dev/null
aws cloudformation describe-stacks --stack-name saaradhigo-github-deploy \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text

echo "== 2. SES identities"
for d in "${DOMAINS[@]}"; do
  if ! aws sesv2 get-email-identity --email-identity "$d" >/dev/null 2>&1; then
    aws sesv2 create-email-identity --email-identity "$d" \
      --dkim-signing-attributes NextSigningKeyLength=RSA_2048_BIT --tags "${TAGS[@]}" >/dev/null
  fi
  aws sesv2 put-email-identity-mail-from-attributes --email-identity "$d" \
    --mail-from-domain "mail.$d" --behavior-on-mx-failure USE_DEFAULT_VALUE
done
aws sesv2 put-account-suppression-attributes --suppressed-reasons BOUNCE COMPLAINT

echo "== 3. Events topic and configuration set $NAME"
TOPIC="arn:aws:sns:${REGION}:${ACCOUNT}:${NAME}-ses-events"
# Create only when missing: once infra/production adopts it, its tags differ and create-topic would fail.
if ! aws sns get-topic-attributes --topic-arn "$TOPIC" >/dev/null 2>&1; then
  aws sns create-topic --name "${NAME}-ses-events" --tags "${TAGS[@]}" >/dev/null
fi
if ! aws sesv2 get-configuration-set --configuration-set-name "$NAME" >/dev/null 2>&1; then
  aws sesv2 create-configuration-set --configuration-set-name "$NAME" \
    --reputation-options ReputationMetricsEnabled=true \
    --suppression-options SuppressedReasons=BOUNCE,COMPLAINT --tags "${TAGS[@]}"
fi
DEST="{\"Enabled\":true,\"MatchingEventTypes\":[\"BOUNCE\",\"COMPLAINT\",\"DELIVERY\",\"REJECT\"],\"SnsDestination\":{\"TopicArn\":\"$TOPIC\"}}"
if aws sesv2 get-configuration-set-event-destinations --configuration-set-name "$NAME" \
    --query 'EventDestinations[].Name' --output text | tr '\t' '\n' | grep -qx ses-events; then
  aws sesv2 update-configuration-set-event-destination --configuration-set-name "$NAME" \
    --event-destination-name ses-events --event-destination "$DEST"
else
  aws sesv2 create-configuration-set-event-destination --configuration-set-name "$NAME" \
    --event-destination-name ses-events --event-destination "$DEST"
fi
echo "topic $TOPIC; the webhook subscription is added by infra/production at launch"

echo "== 4. SES production access"
state=$(aws sesv2 get-account --query '[ProductionAccessEnabled, Details.ReviewDetails.Status]' --output text)
case "$state" in
  True*) echo "Already on; nothing filed." ;;
  *PENDING*) echo "Already under review; nothing filed." ;;
  *) aws sesv2 put-account-details --cli-input-json "file://$WORK/access.json"; echo "Filed." ;;
esac
aws sesv2 get-account --query \
  '{production_access: ProductionAccessEnabled, review: Details.ReviewDetails.Status, case: Details.ReviewDetails.CaseId, max_24h: SendQuota.Max24HourSend}' \
  --output table

echo "== 5. New GoDaddy records (DKIM, 3 CNAMEs per domain). MAIL FROM and DMARC records already exist."
for d in "${DOMAINS[@]}"; do
  for t in $(aws sesv2 get-email-identity --email-identity "$d" --query 'DkimAttributes.Tokens' --output text); do
    echo "$d  CNAME  ${t}._domainkey  ->  ${t}.dkim.amazonses.com"
  done
done
echo "Done. Send this whole output back to Claude Code."
