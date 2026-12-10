#!/usr/bin/env bash
# Print the backend image (repo@sha256 digest) for this commit, building it (linux/amd64 +
# linux/arm64) only if that tag is not in ECR yet. QA and production have separate registries
# (saaradhigo-qa/* and saaradhigo/*): QA can never write an image production deploys, so
# production builds its own image from main.
#   usage: backend-image.sh <qa|prod> <region>   (needs docker buildx with QEMU for a build)
set -euo pipefail
PREFIX="$1"
REGION="$2"
if [ "$PREFIX" = "qa" ]; then REPO=saaradhigo-qa/backend; else REPO=saaradhigo/backend; fi
URI="$(aws sts get-caller-identity --query Account --output text).dkr.ecr.${REGION}.amazonaws.com/${REPO}"
TAG="${PREFIX}-$(git rev-parse HEAD)"
# base/health.py reads this file, so /healthz and /version name the commit an AWS image was built from.
git rev-parse HEAD > .build-revision

digest_of() {
  aws ecr describe-images --region "$REGION" --repository-name "$REPO" --image-ids "imageTag=$1" \
    --query 'imageDetails[0].imageDigest' --output text 2>/dev/null || true
}

DIGEST=$(digest_of "$TAG")
if [ -z "$DIGEST" ] || [ "$DIGEST" = "None" ]; then
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${URI%%/*}" >&2
  docker buildx build --platform linux/amd64,linux/arm64 --provenance=false -f dockerfile \
    -t "${URI}:${TAG}" --push . >&2
  DIGEST=$(digest_of "$TAG")
fi
echo "${URI}@${DIGEST}"
