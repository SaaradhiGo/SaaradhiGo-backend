#!/usr/bin/env bash
# Create (once) the ECR repositories QA and production share in ap-south-1, and (always) apply the
# lifecycle rule. Tags: qa-<tree> (built for QA), prod-<tree> (promoted to production).
#   usage: ensure-registry.sh <region>
set -euo pipefail
REGION="$1"
HERE="$(cd "$(dirname "$0")" && pwd)"
for repo in saaradhigo/backend saaradhigo/web; do
  aws ecr describe-repositories --region "$REGION" --repository-names "$repo" >/dev/null 2>&1 || \
    aws ecr create-repository --region "$REGION" --repository-name "$repo" \
      --image-tag-mutability IMMUTABLE --image-scanning-configuration scanOnPush=true \
      --encryption-configuration encryptionType=AES256 \
      --tags Key=project,Value=saaradhigo >/dev/null
  aws ecr put-lifecycle-policy --region "$REGION" --repository-name "$repo" \
    --lifecycle-policy-text "file://$HERE/ecr-lifecycle.json" >/dev/null
done
