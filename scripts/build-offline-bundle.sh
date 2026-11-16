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
# Image names. Every image goes into the bundle under a name of its own,
# fim-offline/<name>:<version>-<arch>, so that neither this host nor the
# target host has an existing tag changed:
#   - third-party images are pulled by digest (the digest of the target
#     architecture's image in the manifest list the floating tag, e.g.
#     postgres:16-alpine, points at now, resolved with
#     `docker buildx imagetools inspect`), which leaves the local
#     postgres:16-alpine etc. alone, and tagged fim-offline/postgres:16.9-<arch>;
#   - the application and sandbox images (fim-one:<TAG>-<arch>,
#     fim-sandbox:python-<arch>, as scripts/build-images.sh names them) are
#     tagged fim-offline/fim-one:<TAG>-<arch> and
#     fim-offline/fim-sandbox:<TAG>-<arch>.
# images.txt records each image's source, version, image id and digest.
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

usage() { sed -n '2,45p' "${script}"; }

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

# "postgres:16-alpine" -> "postgres"
repo_of() { printf '%s' "${1%%[:@]*}"; }

# The version an image reports in its environment (PG_VERSION, ...).
image_version() {
  local ref="$1" var
  case "$(repo_of "$2")" in
    postgres) var=PG_VERSION ;;
    redis) var=REDIS_VERSION ;;
    node) var=NODE_VERSION ;;
    *) die "no version variable known for $2" ;;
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
  app_build="fim-one:${tag}-${arch}"
  sandbox_build="fim-sandbox:python-${arch}"
  app_image="fim-offline/fim-one:${tag}-${arch}"
  sandbox_image="fim-offline/fim-sandbox:${tag}-${arch}"
  app_tar="fim-one-${tag}-${arch}.tar"

  log "Bundle ${name}"
  if [[ "${skip_build}" == "0" ]]; then
    run "${repo}/scripts/build-images.sh" --platform "${arch}" --tag "${tag}"
  fi

  # Each entry: <bundle ref> <tar> <version> <source> <digest>
  entries=()
  entries+=("${app_image} ${app_tar} ${tag} ${app_build} -")
  entries+=("${sandbox_image} ${app_tar} ${tag} ${sandbox_build} -")
  for src in "${THIRD_PARTY_IMAGES[@]}"; do
    image_repo="$(repo_of "${src}")"
    if [[ "${dry_run}" == "1" ]]; then
      printf '  would run: docker buildx imagetools inspect %s (digest)\n' "${src}"
      printf '  would run: docker pull %s@<linux/%s digest>\n' "${image_repo}" "${arch}"
      entries+=("fim-offline/${image_repo}:<version>-${arch} ${image_repo}-<version>-${arch}.tar <version> ${src} <digest>")
      continue
    fi
    # The digest of this architecture's image in the manifest list ${src}
    # points at now. Pulled by that digest, nothing is tagged, so the local
    # ${src} (whatever architecture it is) is left as it was.
    manifests="$(docker buildx imagetools inspect "${src}" --format \
      '{{range .Manifest.Manifests}}{{.Platform.OS}}/{{.Platform.Architecture}}{{with .Platform.Variant}}/{{.}}{{end}} {{.Digest}}{{"\n"}}{{end}}')" \
      || die "cannot resolve the digest of ${src} (needs network access and docker buildx)"
    digest="$(awk -v want="linux/${arch}" '$1 == want || index($1, want "/") == 1 { print $2; exit }' <<<"${manifests}")"
    [[ "${digest}" == sha256:* ]] || die "${src} has no linux/${arch} image"
    pinned="${image_repo}@${digest}"
    docker pull "${pinned}"
    version="$(image_version "${pinned}" "${src}")"
    [[ "${version}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || die "cannot read the version of ${src}"
    ref="fim-offline/${image_repo}:${version}-${arch}"
    docker tag "${pinned}" "${ref}"
    entries+=("${ref} ${image_repo}-${version}-${arch}.tar ${version} ${src} ${digest}")
  done

  run docker tag "${app_build}" "${app_image}"
  run docker tag "${sandbox_build}" "${sandbox_image}"

  log "Images:"
  for entry in "${entries[@]}"; do
    # shellcheck disable=SC2086
    set -- ${entry}
    printf '  %-40s images/%s  (from %s)\n' "$1" "$2" "$4"
  done

  if [[ "${dry_run}" == "0" ]]; then
    for entry in "${entries[@]}"; do
      # shellcheck disable=SC2086
      set -- ${entry}
      docker image inspect "$1" >/dev/null 2>&1 || die "image $1 is not present"
      got="$(image_arch "$1")"
      [[ "${got}" == "${arch}" ]] || die "image $1 is ${got}, not ${arch}"
    done
  fi

  run rm -rf "${bundle}"
  run mkdir -p "${bundle}/images" "${bundle}/helm"

  run docker save -o "${bundle}/images/${app_tar}" "${app_image}" "${sandbox_image}"
  for entry in "${entries[@]:2}"; do
    # shellcheck disable=SC2086
    set -- ${entry}
    run docker save -o "${bundle}/images/$2" "$1"
  done

  run cp "${repo}/docker-compose.yml" "${repo}/example.env" "${bundle}/"
  run cp "${repo}/deploy/offline/install.sh" "${bundle}/install.sh"
  run chmod +x "${bundle}/install.sh"
  run cp -R "${repo}/deploy/helm/fim-one" "${bundle}/helm/fim-one"

  if [[ "${dry_run}" == "1" ]]; then
    printf '  would write: %s, bundle.env, images.txt, SHA256SUMS\n' \
      "${bundle}/docker-compose.offline.yml"
  else
    # The bundle reference of the third-party image of repository $1.
    image_for() {
      local want="$1" entry
      for entry in "${entries[@]:2}"; do
        # shellcheck disable=SC2086
        set -- ${entry}
        if [[ "$(repo_of "$4")" == "${want}" ]]; then
          printf '%s' "$1"
          return
        fi
      done
      die "no bundle image for ${want}"
    }
    sed -e "s|__APP_IMAGE__|${app_image}|g" \
        -e "s|__SANDBOX_IMAGE__|${sandbox_image}|g" \
        -e "s|__POSTGRES_IMAGE__|$(image_for postgres)|g" \
        -e "s|__REDIS_IMAGE__|$(image_for redis)|g" \
        -e "s|__NODE_IMAGE__|$(image_for node)|g" \
        "${repo}/deploy/offline/docker-compose.offline.yml" > "${bundle}/docker-compose.offline.yml"
    printf 'BUNDLE_TAG=%s\nBUNDLE_ARCH=%s\n' "${tag}" "${arch}" > "${bundle}/bundle.env"

    {
      echo "# <image> <file under images/> <architecture> <version> <image id> <source> <digest>"
      for entry in "${entries[@]}"; do
        # shellcheck disable=SC2086
        set -- ${entry}
        printf '%s %s %s %s %s %s %s\n' "$1" "$2" "${arch}" "$3" "$(image_id "$1")" "$4" "$5"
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
