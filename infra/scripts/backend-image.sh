#!/usr/bin/env bash
# Print the backend image (repo@sha256 digest) for this commit's source tree, building it only if
# needed. QA builds qa-<tree> (linux/amd64 + linux/arm64). Production reuses QA's image for the same
# tree (a dev -> main merge keeps the tree), tagging the SAME manifest prod-<tree>, so what passed QA
# is byte-for-byte what ships; it builds only if QA never built that tree.
#   usage: backend-image.sh <qa|prod> <region>   (needs docker buildx with QEMU for a build)
set -euo pipefail
PREFIX="$1"
REGION="$2"
REPO=saaradhigo/backend
URI="$(aws sts get-caller-identity --query Account --output text).dkr.ecr.${REGION}.amazonaws.com/${REPO}"
TREE=$(git rev-parse 'HEAD^{tree}')
TAG="${PREFIX}-${TREE}"

digest_of() {
  aws ecr describe-images --region "$REGION" --repository-name "$REPO" --image-ids "imageTag=$1" \
    --query 'imageDetails[0].imageDigest' --output text 2>/dev/null || true
}

DIGEST=$(digest_of "$TAG")
if { [ -z "$DIGEST" ] || [ "$DIGEST" = "None" ]; } && [ "$PREFIX" = "prod" ]; then
  QA_DIGEST=$(digest_of "qa-${TREE}")
  if [ -n "$QA_DIGEST" ] && [ "$QA_DIGEST" != "None" ]; then
    read -r MEDIA_TYPE < <(aws ecr batch-get-image --region "$REGION" --repository-name "$REPO" \
      --image-ids "imageDigest=$QA_DIGEST" --query 'images[0].imageManifestMediaType' --output text)
    MANIFEST=$(aws ecr batch-get-image --region "$REGION" --repository-name "$REPO" \
      --image-ids "imageDigest=$QA_DIGEST" --query 'images[0].imageManifest' --output text)
    aws ecr put-image --region "$REGION" --repository-name "$REPO" --image-tag "$TAG" \
      --image-manifest "$MANIFEST" --image-manifest-media-type "$MEDIA_TYPE" >/dev/null
    DIGEST=$(digest_of "$TAG")
    [ "$DIGEST" = "$QA_DIGEST" ] || { echo "::error::promoted digest $DIGEST differs from QA's $QA_DIGEST" >&2; exit 1; }
    echo "promoted the QA image qa-${TREE}" >&2
  fi
fi
if [ -z "$DIGEST" ] || [ "$DIGEST" = "None" ]; then
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${URI%%/*}" >&2
  docker buildx build --platform linux/amd64,linux/arm64 --provenance=false -f dockerfile \
    -t "${URI}:${TAG}" --push . >&2
  DIGEST=$(digest_of "$TAG")
fi
echo "${URI}@${DIGEST}"
