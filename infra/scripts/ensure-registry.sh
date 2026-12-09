#!/usr/bin/env bash
# Create (once) one environment's ECR repositories and (always) apply the lifecycle rule (keep the
# last 10 qa- and prod- images). QA: saaradhigo-qa/*; production: saaradhigo/* (QA cannot touch).
#   usage: ensure-registry.sh <region> <saaradhigo|saaradhigo-qa>
set -euo pipefail
REGION="$1"
NAMESPACE="$2"
HERE="$(cd "$(dirname "$0")" && pwd)"
for repo in "$NAMESPACE/backend" "$NAMESPACE/web"; do
  aws ecr describe-repositories --region "$REGION" --repository-names "$repo" >/dev/null 2>&1 || \
    aws ecr create-repository --region "$REGION" --repository-name "$repo" \
      --image-tag-mutability IMMUTABLE --image-scanning-configuration scanOnPush=true \
      --encryption-configuration encryptionType=AES256 \
      --tags Key=project,Value=saaradhigo >/dev/null
  aws ecr put-lifecycle-policy --region "$REGION" --repository-name "$repo" \
    --lifecycle-policy-text "file://$HERE/ecr-lifecycle.json" >/dev/null
done
