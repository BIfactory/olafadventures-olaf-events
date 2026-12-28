#!/usr/bin/env bash
# OLAF deploy orchestrator — ported from hulinl/slotly/infra/deploy.sh.
#
# Run from repo root:
#   ./infra/deploy.sh provision   # new environment only: providers, RG + resources
#   ./infra/deploy.sh build       # build main from a clean export, push a new tag
#   ./infra/deploy.sh release     # roll the Container App to a checked digest
#   ./infra/deploy.sh migrate     # disabled: entrypoint.sh runs migrations
#   ./infra/deploy.sh logs        # tail backend logs
#   ./infra/deploy.sh smoke       # GET /healthz
#
# Requires: az CLI logged in, docker running, gh CLI logged in.

set -euo pipefail

# The target is always explicit: no default resource group, subscription
# or location, and nothing is read from Azure before require_target.
RG="${OLAF_RG:-}"
LOCATION="${OLAF_LOCATION:-}"
GITHUB_REPO="${OLAF_GITHUB_REPO:-https://github.com/hulinl/olaf}"
GITHUB_BRANCH="${OLAF_GITHUB_BRANCH:-main}"
SUBSCRIPTION="${OLAF_SUBSCRIPTION:-}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INFRA="$ROOT/infra"
SECRETS="$INFRA/.secrets"
mkdir -p "$SECRETS"

fail() { echo "STOP: $*" >&2; exit 1; }

# Temporary files of build/release, removed on any exit.
WORK=""
CID=""
cleanup() {
  if [[ -n "$CID" ]]; then docker rm -f "$CID" >/dev/null 2>&1 || true; fi
  if [[ -n "$WORK" ]]; then rm -rf -- "$WORK"; fi
}
trap cleanup EXIT

# Every Azure subcommand names its target and the active az login must be
# on that subscription. A failed Azure query always stops the script; it
# is never taken to mean that a resource does not exist.
require_target() {
  [[ -n "$RG" ]] || fail "set OLAF_RG (there is no default resource group)"
  [[ "${OLAF_CONFIRM_RG:-}" == "$RG" ]] || fail "set OLAF_CONFIRM_RG to the same value as OLAF_RG"
  [[ "$SUBSCRIPTION" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] \
    || fail "set OLAF_SUBSCRIPTION to the subscription id"
  local active
  active=$(az account show --query id -o tsv) || fail "cannot read the active subscription"
  [[ "$active" == "$SUBSCRIPTION" ]] || fail "the active subscription is not OLAF_SUBSCRIPTION"
}

rg_exists() {
  local out
  out=$(az group exists -n "$RG") || fail "cannot check resource group $RG"
  case "$out" in
    true) return 0 ;;
    false) return 1 ;;
    *) fail "unexpected answer when checking resource group $RG" ;;
  esac
}

require_existing_rg() { rg_exists || fail "resource group $RG does not exist"; }

# ---------------------------------------------------------------------------

generate_secret() {
  python3 -c "import secrets;print(secrets.token_urlsafe(48))"
}

ensure_secret() {
  local name=$1 generator=$2
  local f="$SECRETS/$name"
  if [[ ! -f "$f" ]]; then
    "$generator" > "$f"
    chmod 600 "$f"
    echo "  generated $name → $f" >&2
  fi
  cat "$f"
}

provision() {
  require_target
  # Only for a new environment: running it against an existing one would
  # regenerate the database password and Django secret key (when
  # infra/.secrets is missing) and replace the app configuration.
  if rg_exists; then
    fail "resource group $RG already exists; provision is only for a new environment"
  fi
  [[ -n "$LOCATION" ]] || fail "set OLAF_LOCATION for the new environment"

  echo "==> Registering Azure providers (idempotent)..."
  for p in Microsoft.App Microsoft.DBforPostgreSQL Microsoft.ContainerRegistry \
           Microsoft.Web Microsoft.Communication Microsoft.OperationalInsights \
           Microsoft.Insights Microsoft.Storage Microsoft.Network; do
    az provider register -n "$p" --wait >/dev/null
    echo "  $p registered"
  done

  echo "==> Creating resource group $RG in $LOCATION..."
  az group create -n "$RG" -l "$LOCATION" -o table

  local pg_password
  pg_password=$(ensure_secret postgres_admin_password generate_secret)
  local django_secret
  django_secret=$(ensure_secret django_secret_key generate_secret)

  local github_token=""
  if [[ -f "$SECRETS/github_token" ]]; then
    github_token=$(cat "$SECRETS/github_token")
  fi

  # Preserve currently-deployed image so re-provisioning doesn't revert.
  local current_image
  current_image=$(az containerapp show -g "$RG" -n olaf-api \
    --query "properties.template.containers[0].image" -o tsv 2>/dev/null || echo "")
  local image_param=""
  if [[ -n "$current_image" ]]; then
    image_param="backendInitialImage=$current_image"
    echo "  preserving current image: $current_image"
  fi

  # Web Push VAPID keys — generated outside the script with py-vapid.
  # Empty values disable push at the backend layer (subscribe endpoint
  # returns 503), so first-time provisioning without keys is fine.
  local vapid_public=""
  local vapid_private=""
  if [[ -f "$SECRETS/vapid_public_key" ]]; then
    vapid_public=$(cat "$SECRETS/vapid_public_key")
  fi
  if [[ -f "$SECRETS/vapid_private_key" ]]; then
    vapid_private=$(cat "$SECRETS/vapid_private_key")
  fi

  echo "==> Deploying Bicep template..."
  az deployment group create \
    --resource-group "$RG" \
    --template-file "$INFRA/main.bicep" \
    --parameters \
      postgresPassword="$pg_password" \
      djangoSecretKey="$django_secret" \
      githubRepo="$GITHUB_REPO" \
      githubBranch="$GITHUB_BRANCH" \
      githubToken="$github_token" \
      vapidPublicKey="$vapid_public" \
      vapidPrivateKey="$vapid_private" \
      $image_param \
    --query 'properties.outputs' -o json > "$SECRETS/last_outputs.json"
  echo "  outputs:"
  python3 -m json.tool < "$SECRETS/last_outputs.json"

  # Bicep doesn't currently declare the Container App custom-hostname
  # binding; re-bind api.olaf.events after every provision so the
  # custom domain stays attached.
  for host in api.olaf.events; do
    if ! az containerapp hostname list -g "$RG" -n olaf-api \
        --query "[?name=='$host'] | length(@)" -o tsv 2>/dev/null | grep -q '^1$'; then
      echo "==> Re-binding $host on olaf-api..."
      az containerapp hostname add -g "$RG" -n olaf-api --hostname "$host" >/dev/null 2>&1 || true
      az containerapp hostname bind -g "$RG" -n olaf-api --hostname "$host" \
        --environment olaf-env --validation-method CNAME >/dev/null 2>&1 || true
    fi
  done

  echo
  echo "✓ Provisioning complete. Outputs saved to $SECRETS/last_outputs.json"
}

_outputs() {
  [[ -f "$SECRETS/last_outputs.json" ]] || fail "missing $SECRETS/last_outputs.json"
  cat "$SECRETS/last_outputs.json"
}

_output() {
  local v
  v=$(_outputs | jq -er ".$1.value") || fail "output $1 is missing in last_outputs.json"
  echo "$v"
}

# Commit of main on GitHub, available in the local object store.
_verified_main() {
  local main
  main=$(git -C "$ROOT" ls-remote origin refs/heads/main | cut -f1) || fail "cannot read main from origin"
  [[ "$main" =~ ^[0-9a-f]{40}$ ]] || fail "unexpected answer for main from origin"
  git -C "$ROOT" fetch -q origin main || fail "cannot fetch main"
  git -C "$ROOT" cat-file -e "$main^{commit}" || fail "main commit is not available locally"
  echo "$main"
}

# Checksums of all files under a directory, with the exclusions of
# apps/api/.dockerignore and the build-time staticfiles.
_hashlist() {
  ( cd "$1" && find . \( -name .venv -o -name __pycache__ -o -name .pytest_cache \
        -o -name .ruff_cache -o -name staticfiles -o -name media -o -name private_media \) -prune \
      -o -type f -not -name '*.pyc' -not -name .env -not -name '.env.*' -not -name .gitignore \
      -not -name .DS_Store -not -name .dockerignore -print0 \
    | LC_ALL=C sort -z | xargs -0 -r sha256sum ) | LC_ALL=C sort
}

build() {
  require_target
  require_existing_rg
  local acr_login_server acr_name main tag tags digest
  acr_login_server=$(_output acrLoginServer)
  acr_name=$(_output acrName)

  # Only the current main commit on GitHub, from a clean export (never the
  # working tree). The tag is the commit, is never reused, and :latest is
  # not written.
  main=$(_verified_main)
  tag="${main:0:7}"
  tags=$(az acr repository show-tags --name "$acr_name" --repository olaf-api -o tsv) \
    || fail "cannot list olaf-api tags"
  if grep -qx "$tag" <<<"$tags"; then
    fail "olaf-api:$tag already exists; tags are never overwritten"
  fi

  WORK=$(mktemp -d)
  git -C "$ROOT" archive "$main" apps/api | tar -x -C "$WORK"

  echo "==> Logging into ACR ($acr_name)..."
  az acr login --name "$acr_name"

  echo "==> Building backend image (linux/amd64) from main $main → $acr_login_server/olaf-api:$tag"
  docker buildx build \
    --platform linux/amd64 \
    -f "$WORK/apps/api/Dockerfile.prod" \
    -t "$acr_login_server/olaf-api:$tag" \
    --label "org.opencontainers.image.revision=$main" \
    --push \
    "$WORK/apps/api"

  digest=$(az acr repository show --name "$acr_name" --image "olaf-api:$tag" --query digest -o tsv) \
    || fail "cannot read the digest of olaf-api:$tag"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "unexpected digest for olaf-api:$tag"
  echo "✓ Image pushed: $acr_login_server/olaf-api:$tag"
  echo "  release with: OLAF_COMMIT=$main OLAF_DIGEST=$digest"
}

release() {
  require_target
  require_existing_rg
  local backend_name acr_login_server acr_name commit digest main tagged dfhash missing extra
  backend_name=$(_output backendName)
  acr_login_server=$(_output acrLoginServer)
  acr_name=$(_output acrName)
  commit="${OLAF_COMMIT:-}"
  digest="${OLAF_DIGEST:-}"
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "set OLAF_COMMIT to the full id of the built commit"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "set OLAF_DIGEST to sha256:<64 hex>"

  # The commit must be on main on GitHub.
  main=$(_verified_main)
  git -C "$ROOT" merge-base --is-ancestor "$commit" "$main" || fail "OLAF_COMMIT is not on main"

  # The build tag of that commit must point at exactly this digest.
  tagged=$(az acr repository show --name "$acr_name" --image "olaf-api:${commit:0:7}" --query digest -o tsv) \
    || fail "cannot read olaf-api:${commit:0:7}"
  [[ "$tagged" == "$digest" ]] || fail "olaf-api:${commit:0:7} does not point at OLAF_DIGEST"

  # A digest that exists in ACR is not enough: the files in the image's
  # /app must match the source of the commit.
  WORK=$(mktemp -d)
  mkdir -p "$WORK/img" "$WORK/src"
  az acr login --name "$acr_name"
  docker pull -q "$acr_login_server/olaf-api@$digest" >/dev/null
  CID=$(docker create "$acr_login_server/olaf-api@$digest")
  docker export "$CID" | tar -x -C "$WORK/img" app
  git -C "$ROOT" archive "$commit" apps/api | tar -x -C "$WORK/src"
  [[ -d "$WORK/img/app" ]] || fail "the image has no /app"
  _hashlist "$WORK/img/app" > "$WORK/h-img.txt"
  _hashlist "$WORK/src/apps/api" > "$WORK/h-src.txt"
  [[ -s "$WORK/h-img.txt" && -s "$WORK/h-src.txt" ]] || fail "empty file list"
  missing=$(LC_ALL=C comm -13 "$WORK/h-img.txt" "$WORK/h-src.txt")
  [[ -z "$missing" ]] || fail "the image content differs from commit $commit"
  # The only file allowed on top of the source is a copy of Dockerfile.prod.
  dfhash=$(sha256sum "$WORK/src/apps/api/Dockerfile.prod" | cut -c1-64)
  extra=$(LC_ALL=C comm -23 "$WORK/h-img.txt" "$WORK/h-src.txt" | cut -c1-64 | { grep -vx "$dfhash" || true; })
  [[ -z "$extra" ]] || fail "the image contains files that are not in commit $commit"
  echo "  image content matches commit $commit"

  echo "==> Updating Container App $backend_name → $acr_login_server/olaf-api@$digest"
  az containerapp update \
    --resource-group "$RG" \
    --name "$backend_name" \
    --image "$acr_login_server/olaf-api@$digest" \
    --query 'properties.latestRevisionName' -o tsv
}
migrate() {
  # entrypoint.sh runs migrate and createcachetable when each revision
  # starts; running them again in a live container is disabled.
  fail "migrate is disabled: entrypoint.sh runs migrations when a revision starts"
}
logs() {
  require_target
  local backend_name
  backend_name=$(_outputs | jq -r '.backendName.value')
  az containerapp logs show \
    --resource-group "$RG" \
    --name "$backend_name" \
    --follow
}

smoke() {
  local backend_fqdn
  backend_fqdn=$(_outputs | jq -r '.backendFqdn.value')
  echo "==> GET https://$backend_fqdn/healthz"
  curl -sS "https://$backend_fqdn/healthz"
  echo
}

swa() {
  # Static Web App via `az staticwebapp create --login-with-github`.
  #
  # Avoids the personal-access-token dance the Bicep route needs:
  # Azure opens a browser, you click "Authorize Azure Static Web Apps"
  # in GitHub, Azure installs the SWA GitHub App on the repo. The PAT
  # never leaves Azure's side. Output capture is then patched into the
  # Bicep outputs so subsequent re-provisions know the SWA exists.
  require_target
  require_existing_rg
  local swa_name="olaf-frontend" existing
  existing=$(az staticwebapp list -g "$RG" --query "[?name=='$swa_name'].name" -o tsv) \
    || fail "cannot list Static Web Apps in $RG"
  [[ -z "$existing" ]] || fail "Static Web App $swa_name already exists"
  echo "==> Creating Static Web App $swa_name (browser auth in a moment)..."
  echo "    A browser tab will open. Click 'Authorize Azure Static Web Apps'."
  az staticwebapp create \
    --resource-group "$RG" \
    --name "$swa_name" \
    --location "westeurope" \
    --source "$GITHUB_REPO" \
    --branch "$GITHUB_BRANCH" \
    --app-location "/apps/web" \
    --output-location ".next" \
    --login-with-github

  local swa_host
  swa_host=$(az staticwebapp show -g "$RG" -n "$swa_name" --query "defaultHostname" -o tsv)
  echo
  echo "✓ Static Web App created."
  echo "  default hostname: $swa_host"
  echo "  GitHub Actions workflow was added to the repo (push-on-main)."
  echo
  echo "  Next: re-run 'provision' so the apex ALIAS + www CNAME in DNS"
  echo "  zone get pointed at this SWA."
}

usage() {
  cat <<USAGE
OLAF deploy orchestrator. Subcommands:

  provision   one-time: register providers, create RG, deploy Bicep
  swa         create Static Web App via browser auth (no PAT needed)
  build       build the current main commit from a clean export, push a new tag
  release     roll the Container App to OLAF_DIGEST after checking its content
  migrate     disabled (entrypoint.sh runs migrations on each revision start)
  logs        tail backend logs
  smoke       hit /healthz on the live URL

Required for Azure subcommands: OLAF_RG, OLAF_CONFIRM_RG (same value),
  OLAF_SUBSCRIPTION; provision: OLAF_LOCATION; release: OLAF_COMMIT, OLAF_DIGEST
Optional: OLAF_GITHUB_REPO, OLAF_GITHUB_BRANCH
USAGE
}

case "${1:-}" in
  provision) provision ;;
  swa)       swa ;;
  build)     build ;;
  release)   release ;;
  migrate)   migrate ;;
  logs)      logs ;;
  smoke)     smoke ;;
  *)         usage; exit 1 ;;
esac
