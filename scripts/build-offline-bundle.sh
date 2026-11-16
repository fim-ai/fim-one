#!/usr/bin/env bash
# Build an offline installation bundle of FIM One for one CPU architecture:
# every image the services run, the compose files, example.env, the Helm
# chart, an installer that needs no network access, and SHA256SUMS.
#
# Usage:
#   scripts/build-offline-bundle.sh [--platform amd64|arm64|all] [--tag TAG]
#                                   [--out DIR] [--skip-build] [--no-archive]
#                                   [--dry-run]
#
#   --platform    architecture(s) (default: the Docker host's own). One
#                 bundle per architecture.
#   --tag         application image tag (default: the version in
#                 pyproject.toml)
#   --out         output directory (default: ./dist/offline)
#   --skip-build  use fim-one:<TAG>-<arch> and fim-sandbox:python-<arch> as
#                 they are (built earlier by scripts/build-images.sh)
#   --no-archive  leave the bundle as a directory, do not write the .tar
#   --dry-run     print the image list and every command, change nothing
#
# Output, per architecture:
#   DIR/fim-one-offline-<TAG>-<arch>/        the bundle directory
#   DIR/fim-one-offline-<TAG>-<arch>.tar     the same, as one archive
#   DIR/fim-one-offline-<TAG>-<arch>.tar.sha256
#
# On the target host: tar -xf the archive, cd into it, ./install.sh
# (see install.sh --help and docs/deployment/offline-install.mdx).
#
# Third-party images are pulled for the target architecture
# (`docker pull --platform`). With Docker's classic image store, pulling a
# non-native architecture re-points the local tag (e.g. postgres:16-alpine)
# at that architecture; pull the native one again afterwards if this host
# uses it. With the containerd image store both are kept.
#
# Building the application images of a non-native architecture runs under
# QEMU; see scripts/build-images.sh.

set -euo pipefail

script="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
caller_dir="$PWD"
repo="$(cd "$(dirname "${script}")/.." && pwd)"

# The images the services run besides the application's own. Keep in step
# with docker-compose.yml (postgres, redis), the sandbox's default
# DOCKER_NODE_IMAGE (node_exec) and deploy/helm/fim-one/values.yaml;
# tests/test_offline_bundle.py checks that they agree.
THIRD_PARTY_IMAGES=(
  "postgres:16-alpine"
  "redis:7-alpine"
  "node:20-slim"
)

platform=""
tag=""
out_dir=""
skip_build=0
archive=1
dry_run=0

usage() { sed -n '2,36p' "${script}"; }

need_value() {
  if [[ $# -lt 2 || -z "$2" ]]; then
    echo "$1 needs a value" >&2
    usage >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --platform) need_value "$@"; platform="$2"; shift 2 ;;
    --tag) need_value "$@"; tag="$2"; shift 2 ;;
    --out) need_value "$@"; out_dir="$2"; shift 2 ;;
    --skip-build) skip_build=1; shift ;;
    --no-archive) archive=0; shift ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

log() { printf '\033[1;34m[offline-bundle]\033[0m %s\n' "$*"; }
die() { printf '[offline-bundle] ERROR: %s\n' "$*" >&2; exit 1; }

run() {
  if [[ "${dry_run}" == "1" ]]; then
    printf '  would run: %s\n' "$*"
  else
    "$@"
  fi
}

if [[ -z "${tag}" ]]; then
  tag="$(sed -nE 's/^version = "([^"]+)"/\1/p' "${repo}/pyproject.toml" | head -n1)"
  [[ -n "${tag}" ]] || die "cannot read the version from pyproject.toml; pass --tag"
fi
[[ "${tag}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || die "not a valid image tag: ${tag}"

out_dir="${out_dir:-${repo}/dist/offline}"
[[ "${out_dir}" == /* ]] || out_dir="${caller_dir}/${out_dir}"

if [[ -z "${platform}" ]]; then
  platform="$(docker version --format '{{.Server.Arch}}')"
fi
case "${platform}" in
  all) arches=(amd64 arm64) ;;
  amd64|x86_64) arches=(amd64) ;;
  arm64|aarch64) arches=(arm64) ;;
  *) echo "unsupported platform: ${platform} (use amd64, arm64 or all)" >&2; exit 2 ;;
esac

# "postgres:16-alpine" -> "postgres-16-alpine.tar"
tar_name() { printf '%s.tar' "$(printf '%s' "$1" | tr '/:@' '---')"; }

# The version an image reports in its environment (PG_VERSION, ...), or "-".
image_version() {
  local ref="$1" var
  case "${ref}" in
    postgres:*) var=PG_VERSION ;;
    redis:*) var=REDIS_VERSION ;;
    node:*) var=NODE_VERSION ;;
    *) printf -- '-'; return ;;
  esac
  docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "${ref}" \
    | sed -n "s/^${var}=//p" | head -n1
}

image_arch() { docker image inspect --format '{{.Architecture}}' "$1"; }
image_id() { docker image inspect --format '{{.Id}}' "$1"; }

sha256_files() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

for arch in "${arches[@]}"; do
  name="fim-one-offline-${tag}-${arch}"
  bundle="${out_dir}/${name}"
  app_image="fim-one:${tag}-${arch}"
  sandbox_image="fim-sandbox:python-${arch}"
  app_tar="fim-one-${tag}-${arch}.tar"

  log "Bundle ${name}"
  log "Images:"
  printf '  %-28s images/%s\n' "${app_image}" "${app_tar}" "${sandbox_image}" "${app_tar}"
  for ref in "${THIRD_PARTY_IMAGES[@]}"; do
    printf '  %-28s images/%s\n' "${ref}" "$(tar_name "${ref}")"
  done

  if [[ "${skip_build}" == "0" ]]; then
    run "${repo}/scripts/build-images.sh" --platform "${arch}" --tag "${tag}"
  fi
  for ref in "${THIRD_PARTY_IMAGES[@]}"; do
    run docker pull --platform "linux/${arch}" "${ref}"
  done

  if [[ "${dry_run}" == "0" ]]; then
    for ref in "${app_image}" "${sandbox_image}" "${THIRD_PARTY_IMAGES[@]}"; do
      docker image inspect "${ref}" >/dev/null 2>&1 || die "image ${ref} is not present"
      got="$(image_arch "${ref}")"
      [[ "${got}" == "${arch}" ]] || die "image ${ref} is ${got}, not ${arch}"
    done
  fi

  run rm -rf "${bundle}"
  run mkdir -p "${bundle}/images" "${bundle}/helm"

  run docker save -o "${bundle}/images/${app_tar}" "${app_image}" "${sandbox_image}"
  for ref in "${THIRD_PARTY_IMAGES[@]}"; do
    run docker save -o "${bundle}/images/$(tar_name "${ref}")" "${ref}"
  done

  run cp "${repo}/docker-compose.yml" "${repo}/example.env" "${bundle}/"
  run cp "${repo}/deploy/offline/install.sh" "${bundle}/install.sh"
  run chmod +x "${bundle}/install.sh"
  run cp -R "${repo}/deploy/helm/fim-one" "${bundle}/helm/fim-one"

  if [[ "${dry_run}" == "1" ]]; then
    printf '  would write: %s (image tag %s), bundle.env, images.txt, SHA256SUMS\n' \
      "${bundle}/docker-compose.offline.yml" "${tag}"
  else
    sed "s/__FIM_ONE_TAG__/${tag}/g" "${repo}/deploy/offline/docker-compose.offline.yml" \
      > "${bundle}/docker-compose.offline.yml"
    printf 'BUNDLE_TAG=%s\nBUNDLE_ARCH=%s\n' "${tag}" "${arch}" > "${bundle}/bundle.env"

    {
      echo "# <image> <file under images/> <architecture> <version> <image id>"
      for ref in "${app_image}" "${sandbox_image}"; do
        printf '%s %s %s %s %s\n' "${ref}" "${app_tar}" "${arch}" "${tag}" "$(image_id "${ref}")"
      done
      for ref in "${THIRD_PARTY_IMAGES[@]}"; do
        printf '%s %s %s %s %s\n' "${ref}" "$(tar_name "${ref}")" "${arch}" \
          "$(image_version "${ref}")" "$(image_id "${ref}")"
      done
    } > "${bundle}/images.txt"

    (
      cd "${bundle}"
      files="$(find . -type f ! -name SHA256SUMS | sed 's|^\./||' | LC_ALL=C sort)"
      while read -r f; do sha256_files "${f}"; done <<<"${files}" > SHA256SUMS
    )
  fi

  if [[ "${archive}" == "1" ]]; then
    run tar -cf "${out_dir}/${name}.tar" -C "${out_dir}" "${name}"
    if [[ "${dry_run}" == "0" ]]; then
      (cd "${out_dir}" && sha256_files "${name}.tar" > "${name}.tar.sha256")
    fi
  fi
  log "Bundle ready: ${bundle}"
done
