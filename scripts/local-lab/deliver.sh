#!/usr/bin/env bash
# Local lab delivery for the frontend image. No self-hosted runner (decision L17).
#
# Builds the Vite bundle, builds the existing Dockerfile for linux/amd64, smoke
# tests the container, pushes the immutable-by-convention tag
# <UTC yyyymmddHHMMSS>-<n> to Floci ECR and side-loads it into every node of the
# docker-desktop kind cluster.
#
#   scripts/local-lab/deliver.sh [--attempt N]
#
# Promotion stays on GitHub: dispatch promote-local.yml with the printed tag.
# Floci accepts the emulator credentials, so real AWS credentials are rejected.
set -euo pipefail

readonly REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly LAB_CONTEXT="docker-desktop"
readonly ECR_ENDPOINT="${ECR_ENDPOINT:-http://localhost:4566}"
readonly REGISTRY="${REGISTRY:-000000000000.dkr.ecr.us-east-2.localhost:4566}"
readonly REPOSITORY="${REPOSITORY:-deal-engine/frontend}"
readonly LAB_REGION="${AWS_REGION:-us-east-2}"
readonly KUBE_CONTEXT="${KUBE_CONTEXT:-$LAB_CONTEXT}"
ATTEMPT=1

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
note() { printf '\n== %s\n' "$*"; }
usage() {
  printf 'usage: %s [--attempt N]\n' "${BASH_SOURCE[0]}"
  printf '  --attempt N  retry counter of the promotion tag (default 1)\n'
}

while (($#)); do
  case "$1" in
    --attempt)
      (($# >= 2)) || die "--attempt needs a value"
      ATTEMPT="$2"
      shift 2
      ;;
    --attempt=*) ATTEMPT="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[[ "$ATTEMPT" =~ ^[1-9][0-9]*$ ]] ||
  die "attempt must be a positive integer without leading zeros: '$ATTEMPT'"
TAG="$(date -u +%Y%m%d%H%M%S)-$ATTEMPT"
[[ "$TAG" =~ ^[1-9][0-9]*-[1-9][0-9]*$ ]] || die "invalid promotion tag: '$TAG'"
readonly TAG
readonly IMAGE="$REGISTRY/$REPOSITORY:$TAG"

# Refuse a real AWS profile before touching Docker: the lab is Floci-only.
[[ -z "${AWS_PROFILE:-}" ]] ||
  die "AWS_PROFILE must be unset: the lab uses Floci emulator credentials"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/frontend-local-lab.XXXXXX")"
export DOCKER_CONFIG="$WORK_DIR/docker-config"
mkdir -p "$DOCKER_CONFIG"
CONTAINER="frontend-local-lab-$TAG"

cleanup() {
  docker stop "$CONTAINER" >/dev/null 2>&1 || true
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  docker logout "$REGISTRY" >/dev/null 2>&1 || true
  rm -rf -- "$WORK_DIR"
}
trap cleanup EXIT

note "Preflight"
for tool in docker kubectl aws npm; do
  command -v "$tool" >/dev/null || die "missing required tool: $tool"
done
export AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_SESSION_TOKEN=
export AWS_DEFAULT_REGION="$LAB_REGION" AWS_REGION="$LAB_REGION"
export AWS_EC2_METADATA_DISABLED=true AWS_PAGER=
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
[[ "$KUBE_CONTEXT" == "$LAB_CONTEXT" ]] ||
  die "kube context must be exactly '$LAB_CONTEXT', got '$KUBE_CONTEXT'"
[[ "$(uname -m)" == "x86_64" ]] ||
  die "the lab nodes are linux/amd64; this host is $(uname -m)"
[[ "$ECR_ENDPOINT" =~ ^https?://[^[:space:]]+$ ]] ||
  die "invalid ECR endpoint: '$ECR_ENDPOINT'"
[[ "$REGISTRY" =~ ^[a-zA-Z0-9.-]+(:[0-9]+)?$ ]] ||
  die "invalid registry: '$REGISTRY'"
[[ "$REPOSITORY" =~ ^[a-z0-9]+([._/-][a-z0-9]+)*$ ]] ||
  die "invalid repository: '$REPOSITORY'"

ecr() { aws --endpoint-url "$ECR_ENDPOINT" --region "$LAB_REGION" ecr "$@"; }
mutability="$(ecr describe-repositories --repository-names "$REPOSITORY" \
  --query 'repositories[0].imageTagMutability' --output text 2>/dev/null)" ||
  die "Floci ECR is not reachable at $ECR_ENDPOINT"
[[ "$mutability" == "IMMUTABLE" ]] ||
  die "repository $REPOSITORY must be IMMUTABLE, got '$mutability'"
if ecr describe-images --repository-name "$REPOSITORY" \
  --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
  die "refusing to overwrite the existing tag $IMAGE"
fi

# Node access is checked before any push: a node that cannot be reached must
# fail the delivery before the registry holds an image nobody can run.
mapfile -t nodes < <(kubectl --context "$KUBE_CONTEXT" get nodes \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
((${#nodes[@]} > 0)) ||
  die "no nodes reachable in context '$KUBE_CONTEXT'"
printf 'context %s: %d node(s)\n' "$KUBE_CONTEXT" "${#nodes[@]}"

note "Install and build frontend"
(cd "$REPO_ROOT" && npm ci && npm run build)
[[ -s "$REPO_ROOT/dist/index.html" ]] || die "the build produced no index.html"
[[ -d "$REPO_ROOT/dist/assets" ]] || die "the build produced no assets"

note "Build linux/amd64 image"
docker build --platform linux/amd64 --tag "$IMAGE" "$REPO_ROOT"
platform="$(docker image inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')"
[[ "$platform" == "linux/amd64" ]] ||
  die "expected linux/amd64, got '$platform'"

note "Smoke test"
docker run --detach --name "$CONTAINER" --publish 127.0.0.1:18081:8080 \
  "$IMAGE" >/dev/null
ready=false
for attempt in {1..30}; do
  if docker exec "$CONTAINER" \
      wget -q -O /dev/null http://127.0.0.1:8080/ >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
if [[ "$ready" != true ]]; then
  docker logs "$CONTAINER" || true
  die "the amd64 image never served GET /"
fi
docker exec "$CONTAINER" sh -c 'test "$(id -u)" != 0'
docker exec "$CONTAINER" wget -q -O /dev/null http://127.0.0.1:8080/
docker exec "$CONTAINER" wget -q -O /dev/null \
  http://127.0.0.1:8080/client/route

note "Push $IMAGE"
ecr get-login-password |
  docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
docker push "$IMAGE"
ecr describe-images --repository-name "$REPOSITORY" \
  --image-ids "imageTag=$TAG" >/dev/null ||
  die "Floci did not record the tag $TAG"

note "Side-load into every node of $KUBE_CONTEXT"
archive="$WORK_DIR/image.tar"
docker save "$IMAGE" --output "$archive" >/dev/null
for node in "${nodes[@]}"; do
  docker exec -i "$node" \
    ctr --namespace k8s.io images import - <"$archive" >/dev/null
  # Capture first: piping into grep -q under pipefail can turn ctr's
  # SIGPIPE (reader closed after the match) into a false failure.
  listing="$(docker exec "$node" ctr --namespace k8s.io images ls -q)"
  grep -qxF -e "docker.io/$IMAGE" -e "$IMAGE" <<<"$listing" ||
    die "node $node did not import $IMAGE"
  printf '  %s: %s\n' "$node" "$IMAGE"
done

printf '\nDelivered %s into %d node(s) of %s.\n' \
  "$IMAGE" "${#nodes[@]}" "$KUBE_CONTEXT"
printf 'Tag: %s\n' "$TAG"
cat <<EOF

Next: promote this tag through GitHub, never by rebuilding it.
The promotion workflow is GitHub-hosted and reads the App key from the
gitops-promotion environment, so a branch cannot run it with the secret.

  gh workflow run promote-local.yml \\
    --repo AncientGear/deal-engine-tickets-frontend --ref dev \\
    -f environment=dev -f image-tag=$TAG

Or: GitHub -> Actions -> "Propose local GitOps promotion" -> Run workflow.
Then promote the same tag dev -> staging -> prod.
EOF
