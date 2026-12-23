#!/usr/bin/env bash
# Install FIM One from an offline bundle (made by scripts/build-offline-bundle.sh)
# on a host without internet access. Run it from the unpacked bundle; the
# bundle directory becomes the installation directory (./data, ./uploads
# and .env live next to this script).
#
# Usage:
#   ./install.sh [--dry-run] [--no-start] [--skip-load]
#       Check the host, verify SHA256SUMS, load every image of the bundle,
#       create .env (first install only) and start the services with
#       docker compose. Nothing is pulled or downloaded.
#   ./install.sh push REGISTRY [--dry-run]
#       For Kubernetes: verify and load the images, tag the application,
#       PostgreSQL and Redis images as the Helm chart names them
#       (REGISTRY/fim-one:<tag>, REGISTRY/postgres:16-alpine,
#       REGISTRY/redis:7-alpine) and push them to that (internal) registry.
#       Then install helm/fim-one with --set global.imageRegistry=REGISTRY.
#
#   --dry-run    run the checks, print every command that changes something
#                (docker load/tag/push, compose up, the .env written) and
#                change nothing
#
# Images are loaded under the bundle's own names
# (fim-offline/<name>:<version>-<arch>, listed in images.txt); no existing
# tag on this host is changed.
#   --no-start   load the images and create .env, do not start the services
#   --skip-load  do not load the images (they are loaded already)
#
# Requirements on the host: Docker Engine >= 20.10 and Docker Compose v2
# >= 2.17 (`docker compose`), and the bundle's CPU architecture.
#
# .env: on the first install, example.env is copied to .env and a block is
# appended with new random JWT_SECRET_KEY, CREDENTIAL_ENCRYPTION_KEY,
# POSTGRES_PASSWORD and FIM_SETUP_TOKEN (asked for when the first
# administrator is created), COMPOSE_PROJECT_NAME=fim-one, COMPOSE_FILE (both compose
# files) and the settings that avoid network access at runtime. An existing
# .env is never changed. Without a .env, if Docker already has volumes of
# the compose project fim-one (an earlier installation), the script stops:
# copy that installation's .env here first (see the upgrade steps in
# docs/deployment/offline-install.mdx). Set
# LLM_BASE_URL, LLM_API_KEY, LLM_MODEL (and the EMBEDDING_* settings) to
# your internal model endpoints before or after the first start.

set -euo pipefail

bundle="$(cd "$(dirname "$0")" && pwd)"
script="${bundle}/$(basename "$0")"

MIN_DOCKER="20.10.0"
MIN_COMPOSE="2.17.0"

mode="install"
registry=""
dry_run=0
start=1
load=1

usage() { sed -n '2,42p' "${script}"; }
log() { printf '[install] %s\n' "$*"; }
die() { printf '[install] ERROR: %s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == "push" ]]; then
  mode="push"
  shift
  [[ $# -ge 1 && -n "$1" && "$1" != --* ]] || { echo "push needs a registry, e.g. registry.local/fim" >&2; exit 2; }
  registry="${1%/}"
  shift
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) dry_run=1; shift ;;
    --no-start) start=0; shift ;;
    --skip-load) load=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Commands that change something: printed under --dry-run.
run() {
  if [[ "${dry_run}" == "1" ]]; then
    printf '  would run: %s\n' "$*"
  else
    "$@"
  fi
}

# 0 when version $1 >= $2 (numeric dotted versions; anything after the
# numbers, such as "-rc1" or "+dfsg", is ignored).
version_ge() {
  local IFS=.
  local -a a b
  read -r -a a <<<"$(printf '%s' "$1" | sed -E 's/^[^0-9]*//; s/[^0-9.].*$//')"
  read -r -a b <<<"$2"
  local i
  for i in 0 1 2; do
    local x="${a[$i]:-0}" y="${b[$i]:-0}"
    if (( 10#${x} > 10#${y} )); then return 0; fi
    if (( 10#${x} < 10#${y} )); then return 1; fi
  done
  return 0
}

sha256_check() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c --quiet SHA256SUMS
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -c --quiet SHA256SUMS
  else
    die "neither sha256sum nor shasum is installed; cannot verify the bundle"
  fi
}

random_hex() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }

# ---------------------------------------------------------------------------
# The bundle
# ---------------------------------------------------------------------------
cd "${bundle}"
[[ -f images.txt && -f SHA256SUMS && -f bundle.env ]] \
  || die "images.txt, SHA256SUMS or bundle.env missing: run this script from an unpacked offline bundle"

# ---------------------------------------------------------------------------
# Host checks
# ---------------------------------------------------------------------------
command -v docker >/dev/null 2>&1 || die "docker is not installed (Docker Engine >= ${MIN_DOCKER} is required)"
docker_version="$(docker version --format '{{.Server.Version}}' 2>/dev/null)" \
  || die "cannot reach the Docker daemon (is it running, and may this user use it? try sudo)"
version_ge "${docker_version}" "${MIN_DOCKER}" \
  || die "Docker ${docker_version} is too old; ${MIN_DOCKER} or newer is required"
log "Docker ${docker_version}"

if [[ "${mode}" == "install" ]]; then
  compose_version="$(docker compose version --short 2>/dev/null)" \
    || die "Docker Compose v2 is missing (the 'docker compose' plugin, >= ${MIN_COMPOSE}); docker-compose v1 is not supported"
  version_ge "${compose_version}" "${MIN_COMPOSE}" \
    || die "Docker Compose ${compose_version} is too old; ${MIN_COMPOSE} or newer is required"
  log "Docker Compose ${compose_version}"
fi

# Verified before anything from the bundle is read or run.
log "Verifying SHA256SUMS..."
sha256_check || die "checksum mismatch: the bundle is damaged or incomplete; copy it again"
log "All files match SHA256SUMS."

BUNDLE_TAG="$(sed -n 's/^BUNDLE_TAG=//p' bundle.env)"
BUNDLE_ARCH="$(sed -n 's/^BUNDLE_ARCH=//p' bundle.env)"
[[ "${BUNDLE_TAG}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ && "${BUNDLE_ARCH}" =~ ^(amd64|arm64)$ ]] \
  || die "bundle.env does not name a valid tag and architecture"

host_arch="$(docker version --format '{{.Server.Arch}}' 2>/dev/null)"
case "${host_arch}" in
  x86_64) host_arch=amd64 ;;
  aarch64) host_arch=arm64 ;;
esac
if [[ "${mode}" == "install" && "${host_arch}" != "${BUNDLE_ARCH}" ]]; then
  die "this bundle is for ${BUNDLE_ARCH}, the Docker host is ${host_arch}: use the ${host_arch} bundle"
fi

# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
# images.txt: <image> <tar under images/> <arch> <version> <id> <source> <digest>
refs=()
tars=()
sources=()
while read -r line; do
  [[ -z "${line}" || "${line}" == \#* ]] && continue
  # shellcheck disable=SC2086
  set -- ${line}
  refs+=("$1")
  tars+=("$2")
  sources+=("$6")
done < images.txt

if [[ "${load}" == "1" ]]; then
  loaded=""
  for i in "${!tars[@]}"; do
    case " ${loaded} " in *" ${tars[$i]} "*) continue ;; esac
    log "Loading images/${tars[$i]}..."
    run docker load -i "images/${tars[$i]}"
    loaded="${loaded} ${tars[$i]}"
  done
fi

if [[ "${mode}" == "push" ]]; then
  # What the Helm chart runs: the application, PostgreSQL and Redis, under
  # the names its values.yaml uses. The sandbox images are not used there.
  for i in "${!refs[@]}"; do
    case "${sources[$i]}" in
      fim-one:*) target="${registry}/fim-one:${BUNDLE_TAG}" ;;
      postgres:*|redis:*) target="${registry}/${sources[$i]}" ;;
      *) continue ;;
    esac
    run docker tag "${refs[$i]}" "${target}"
    run docker push "${target}"
  done
  log "Pushed. Install the chart with:"
  log "  helm install fim-one ./helm/fim-one --set global.imageRegistry=${registry} --set image.tag=${BUNDLE_TAG} \\"
  log "    --set secrets.existingSecret=... --set postgresql.auth.existingSecret=... --set redis.auth.existingSecret=..."
  log "  (keys and passwords are required; see helm/fim-one/README.md \"Keys\")"
  exit 0
fi

# ---------------------------------------------------------------------------
# .env (first install only)
# ---------------------------------------------------------------------------
if [[ -f .env ]]; then
  log ".env exists: left unchanged."
else
  # An earlier installation's database, but not its .env: starting now would
  # put new keys and a new database password in front of the old data.
  existing="$(docker volume ls -q --filter label=com.docker.compose.project=fim-one)" \
    || die "cannot list Docker volumes, so it is unknown whether an earlier installation's database exists; nothing was started"
  if [[ -n "${existing}" ]]; then
    die "Docker already has volumes of the compose project fim-one ($(tr '\n' ' ' <<<"${existing}")) but this directory has no .env.
       Copy the .env of that installation here (and its data/ and uploads/), then run ./install.sh again.
       See \"Upgrade\" in docs/deployment/offline-install.mdx."
  fi
  block="
# --- Added by install.sh (offline bundle ${BUNDLE_TAG}, ${BUNDLE_ARCH}) ---
COMPOSE_PROJECT_NAME=fim-one
COMPOSE_FILE=docker-compose.yml:docker-compose.offline.yml
JWT_SECRET_KEY=$(random_hex)
CREDENTIAL_ENCRYPTION_KEY=$(random_hex)
POSTGRES_PASSWORD=$(random_hex)
# Asked for once, on the page that creates the first administrator.
FIM_SETUP_TOKEN=$(random_hex)
# No network access at runtime: litellm's price table from the image,
# web_fetch without the Jina reader.
LITELLM_LOCAL_MODEL_COST_MAP=True
WEB_FETCH_PROVIDER=httpx
"
  if [[ "${dry_run}" == "1" ]]; then
    log "would create .env from example.env and append:"
    printf '%s\n' "${block}" | sed -E 's/^((JWT_SECRET_KEY|CREDENTIAL_ENCRYPTION_KEY|POSTGRES_PASSWORD|FIM_SETUP_TOKEN)=).*/\1<random>/'
  else
    umask 077
    cp example.env .env
    printf '%s' "${block}" >> .env
    log "Created .env with new keys. Back it up: the keys cannot be recovered."
  fi
fi

if grep -qE '^LLM_BASE_URL=https://api\.openai\.com' "$( [[ -f .env ]] && echo .env || echo example.env )"; then
  log "NOTE: LLM_BASE_URL still points at api.openai.com; set it (and LLM_API_KEY, LLM_MODEL, EMBEDDING_*) to your internal endpoints in .env."
fi

# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
if [[ "${start}" == "0" ]]; then
  log "Not started (--no-start). Start with: docker compose up -d --no-build"
  exit 0
fi
log "Starting the services..."
run docker compose -f docker-compose.yml -f docker-compose.offline.yml up -d --no-build
log "Done. The portal listens on port 3000 of this host. Create the administrator there; the page asks for the setup token:"
log "  grep '^FIM_SETUP_TOKEN=' .env"
if ! grep -qE '^CORS_ORIGINS=.' "$( [[ -f .env ]] && echo .env || echo example.env )"; then
  log "NOTE: to open the portal at another address than http://localhost:3000, set CORS_ORIGINS in .env to that address (http://<this host>:3000) and run: docker compose up -d --no-build"
fi
