#!/usr/bin/env bash
# Create (once) the Terraform state bucket of one environment, in that environment's own region,
# then print the -backend-config flags for `terraform init`. Locking is the S3 lock file.
#   usage: ensure-state.sh <environment: qa|production-in|production-us> <region>
set -euo pipefail
ENVIRONMENT="$1"
REGION="$2"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="saaradhigo-tfstate-${ENVIRONMENT}-${ACCOUNT}"
if ! aws s3api head-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null 2>&1; then
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
    --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
  aws s3api put-bucket-versioning --bucket "$BUCKET" --region "$REGION" \
    --versioning-configuration Status=Enabled
  aws s3api put-bucket-encryption --bucket "$BUCKET" --region "$REGION" \
    --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
  aws s3api put-public-access-block --bucket "$BUCKET" --region "$REGION" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-tagging --bucket "$BUCKET" --region "$REGION" \
    --tagging "TagSet=[{Key=project,Value=saaradhigo},{Key=environment,Value=${ENVIRONMENT%%-*}}]"
fi
echo "-backend-config=bucket=$BUCKET -backend-config=key=${ENVIRONMENT}/terraform.tfstate -backend-config=region=$REGION"
