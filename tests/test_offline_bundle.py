"""The offline bundle carries every image the services run under names of its
own, and its installer never reaches for the network.

``scripts/build-offline-bundle.sh`` saves the images, compose files, the
Helm chart and ``deploy/offline/install.sh`` into one directory with
``SHA256SUMS``; ``install.sh`` checks the host, verifies the checksums, loads
the images, writes a first ``.env`` and starts compose. Both run here
against a stand-in ``docker`` that records its arguments, so nothing is
built, pulled, loaded or started. Neither script may pull or tag a
floating name (``postgres:16-alpine``, ``fim-sandbox:python``, ...) that
other installations on the same host use.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

# PyYAML ships no type information; loaded as a plain module.
yaml = importlib.import_module("yaml")

pytestmark = pytest.mark.skipif(os.name == "nt", reason="bash scripts")

REPO = Path(__file__).resolve().parents[1]
BUNDLE_SCRIPT = REPO / "scripts" / "build-offline-bundle.sh"
CHART = REPO / "deploy" / "helm" / "fim-one"
TAG = "9.9.9"
DIGEST = "sha256:" + "ab" * 32

# Names other installations on a host rely on: never pulled or tagged.
FLOATING = (
    "postgres:16-alpine", "redis:7-alpine", "node:20-slim",
    "fim-sandbox:python", f"fim-one:{TAG}", "fim-one:latest",
)

FAKE_DOCKER = r"""#!/usr/bin/env bash
# Stand-in for docker: records each call, answers what the scripts ask.
printf '%s\n' "$*" >> "${FAKE_DOCKER_LOG}"
case "$1" in
  version)
    [[ "${FAKE_DOCKER_DOWN:-0}" == "1" ]] && exit 1
    case "$*" in
      *Server.Version*) echo "${FAKE_DOCKER_VERSION:-27.3.1}" ;;
      *Server.Arch*) echo "${FAKE_DOCKER_ARCH:-x86_64}" ;;
    esac ;;
  compose)
    if [[ "$2" == "version" ]]; then
      [[ "${FAKE_COMPOSE_VERSION:-2.29.7}" == "missing" ]] && exit 1
      echo "${FAKE_COMPOSE_VERSION:-2.29.7}"
    fi ;;
  buildx)
    # imagetools inspect --format: one "<os>/<arch>[/<variant>] <digest>" per image.
    printf 'linux/amd64 %s\nunknown/unknown sha256:%s\nlinux/arm64/v8 %s\n' \
      "${FAKE_DIGEST}" "$(printf 'cd%.0s' {1..32})" "${FAKE_DIGEST_ARM64:-${FAKE_DIGEST}}" ;;
  volume)
    [[ "${FAKE_VOLUME_LS_FAILS:-0}" == "1" ]] && exit 1
    [[ -n "${FAKE_VOLUMES:-}" ]] && printf '%s\n' ${FAKE_VOLUMES} ;;
  image)
    case "$*" in
      *Architecture*) echo "${FAKE_IMAGE_ARCH:-amd64}" ;;
      *'.Id'*) echo "sha256:0123abcd" ;;
      *Config.Env*)
        printf 'PATH=/usr/bin\nPG_VERSION=16.9\nREDIS_VERSION=7.4.5\nNODE_VERSION=20.19.0\n' ;;
    esac ;;
  save)
    # save -o FILE REF...
    out="$3"; shift 3
    printf 'image archive of %s\n' "$*" > "${out}" ;;
esac
exit 0
"""


def _fake_docker(tmp: Path) -> tuple[Path, Path]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    return bin_dir, tmp / "docker.log"


def _env(bin_dir: Path, log: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(bin_dir.parent),
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_DIGEST": DIGEST,
        "LC_ALL": "C",
    }
    env.update(extra)
    return env


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _touches_floating(calls: list[str]) -> list[str]:
    """Calls that pull or tag one of the shared floating names."""
    bad = []
    for call in calls:
        words = call.split()
        if words[:1] in (["pull"], ["tag"]) and any(name in words for name in FLOATING):
            bad.append(call)
    return bad


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _third_party_images() -> list[str]:
    text = BUNDLE_SCRIPT.read_text()
    block = re.search(r"THIRD_PARTY_IMAGES=\((.*?)\)", text, re.S)
    assert block is not None
    return re.findall(r'"([^"]+)"', block.group(1))


def _build(tmp: Path, *args: str, **env: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bin_dir, log = _fake_docker(tmp)
    out = tmp / "out"
    result = subprocess.run(
        ["bash", str(BUNDLE_SCRIPT), "--tag", TAG, "--out", str(out), *args],
        env=_env(bin_dir, log, **env), capture_output=True, text=True, timeout=120,
    )
    return result, out, log


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[str]]:
    """One bundle made with the stand-in docker, and its docker calls."""
    tmp = tmp_path_factory.mktemp("bundle")
    result, out, log = _build(tmp, "--platform", "amd64", "--skip-build")
    assert result.returncode == 0, result.stderr + result.stdout
    return out, _calls(log)


def _bundle_dir(built: tuple[Path, list[str]]) -> Path:
    return built[0] / f"fim-one-offline-{TAG}-amd64"


class TestImageList:
    def test_bundle_carries_every_image_compose_runs(self) -> None:
        compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())
        pulled = {
            svc["image"] for svc in compose["services"].values()
            if "image" in svc and "build" not in svc
        }
        assert pulled <= set(_third_party_images())

    def test_bundle_carries_the_sandbox_node_image(self) -> None:
        compose = (REPO / "docker-compose.yml").read_text()
        default = re.search(r"DOCKER_NODE_IMAGE:-([^}]+)\}", compose)
        assert default is not None
        assert default.group(1) in _third_party_images()

    def test_chart_defaults_match_the_bundle(self) -> None:
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        for component in ("postgresql", "redis"):
            image = values[component]["image"]
            assert f"{image['repository']}:{image['tag']}" in _third_party_images()


class TestBuildBundle:
    def test_dry_run_changes_nothing(self, tmp_path: Path) -> None:
        result, out, log = _build(tmp_path, "--platform", "arm64", "--dry-run")
        assert result.returncode == 0, result.stderr
        assert not out.exists()
        assert not any(c.startswith(("save", "pull", "tag", "buildx")) for c in _calls(log))
        assert f"fim-offline/fim-one:{TAG}-arm64" in result.stdout
        for src in _third_party_images():
            assert f"(from {src})" in result.stdout
        assert "build-images.sh --platform arm64" in result.stdout

    def test_floating_tags_are_never_pulled_or_tagged(self, built: tuple[Path, list[str]]) -> None:
        calls = built[1]
        assert _touches_floating(calls) == []
        pulls = [c for c in calls if c.startswith("pull")]
        assert pulls == [
            f"pull {src.split(':')[0]}@{DIGEST}"
            for src in _third_party_images()
        ]
        tags = [c.split()[2] for c in calls if c.startswith("tag")]
        assert tags and all(t.startswith("fim-offline/") for t in tags)

    def test_pulls_the_digest_of_the_target_architecture(self, tmp_path: Path) -> None:
        arm = "sha256:" + "ef" * 32
        result, out, log = _build(tmp_path, "--platform", "arm64", "--skip-build",
                                  FAKE_IMAGE_ARCH="arm64", FAKE_DIGEST_ARM64=arm)
        assert result.returncode == 0, result.stderr
        pulls = [c for c in _calls(log) if c.startswith("pull")]
        assert pulls == [f"pull {src.split(':')[0]}@{arm}" for src in _third_party_images()]
        assert _touches_floating(_calls(log)) == []

    def test_bundle_contents(self, built: tuple[Path, list[str]]) -> None:
        bundle = _bundle_dir(built)
        for name in ("docker-compose.yml", "docker-compose.offline.yml", "example.env",
                     "install.sh", "bundle.env", "images.txt", "SHA256SUMS",
                     "helm/fim-one/Chart.yaml", "helm/fim-one/values.yaml"):
            assert (bundle / name).is_file(), name
        assert os.access(bundle / "install.sh", os.X_OK)
        assert (bundle / "bundle.env").read_text() == f"BUNDLE_TAG={TAG}\nBUNDLE_ARCH=amd64\n"

        rows = [line.split() for line in (bundle / "images.txt").read_text().splitlines()
                if not line.startswith("#")]
        assert [r[0] for r in rows] == [
            f"fim-offline/fim-one:{TAG}-amd64", f"fim-offline/fim-sandbox:{TAG}-amd64",
            "fim-offline/postgres:16.9-amd64", "fim-offline/redis:7.4.5-amd64",
            "fim-offline/node:20.19.0-amd64",
        ]
        assert [r[5] for r in rows] == [f"fim-one:{TAG}-amd64", "fim-sandbox:python-amd64",
                                         *_third_party_images()]
        for row in rows:
            assert len(row) == 7
            assert (bundle / "images" / row[1]).is_file()
            assert row[2] == "amd64"
        assert [r[6] for r in rows[2:]] == [DIGEST] * 3

    def test_compose_override_uses_bundle_names_only(self, built: tuple[Path, list[str]]) -> None:
        bundle = _bundle_dir(built)
        override = yaml.safe_load((bundle / "docker-compose.offline.yml").read_text())
        services = override["services"]
        images = {name: svc["image"] for name, svc in services.items()}
        assert images == {
            "sandbox": f"fim-offline/fim-sandbox:{TAG}-amd64",
            "docker-socket-proxy": f"fim-offline/fim-one:{TAG}-amd64",
            "fim-one": f"fim-offline/fim-one:{TAG}-amd64",
            "postgres": "fim-offline/postgres:16.9-amd64",
            "redis": "fim-offline/redis:7.4.5-amd64",
        }
        assert all(svc["pull_policy"] == "never" for svc in services.values())
        for name in ("fim-one", "docker-socket-proxy"):
            env = services[name]["environment"]
            assert env["DOCKER_PYTHON_IMAGE"] == f"fim-offline/fim-sandbox:{TAG}-amd64"
            assert env["DOCKER_SHELL_IMAGE"] == f"fim-offline/fim-sandbox:{TAG}-amd64"
            assert env["DOCKER_NODE_IMAGE"] == "fim-offline/node:20.19.0-amd64"
        assert services["docker-socket-proxy"]["environment"]["SANDBOX_PROXY_ALLOW_PULL"] == "false"

    def test_checksums_cover_every_file(self, built: tuple[Path, list[str]]) -> None:
        bundle = _bundle_dir(built)
        sums = {}
        for line in (bundle / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split(None, 1)
            sums[name.strip()] = digest
        files = {
            str(p.relative_to(bundle)) for p in bundle.rglob("*")
            if p.is_file() and p.name != "SHA256SUMS"
        }
        assert set(sums) == files
        for name, digest in sums.items():
            assert _sha256(bundle / name) == digest, name

    def test_archive_and_its_checksum(self, built: tuple[Path, list[str]]) -> None:
        archive = built[0] / f"fim-one-offline-{TAG}-amd64.tar"
        digest = (built[0] / f"{archive.name}.sha256").read_text().split()[0]
        assert _sha256(archive) == digest

    def test_refuses_an_image_of_the_wrong_architecture(self, tmp_path: Path) -> None:
        result, _, _ = _build(tmp_path, "--platform", "amd64", "--skip-build", FAKE_IMAGE_ARCH="arm64")
        assert result.returncode != 0
        assert "not amd64" in result.stderr

    def test_rejects_unknown_platform(self, tmp_path: Path) -> None:
        result, _, _ = _build(tmp_path, "--platform", "s390x", "--dry-run")
        assert result.returncode == 2


def _install(built: tuple[Path, list[str]], tmp: Path, *args: str,
             env_file: str | None = None, **env: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bundle = tmp / "bundle"
    shutil.copytree(_bundle_dir(built), bundle)
    if env_file is not None:
        (bundle / ".env").write_text(env_file)
    bin_dir, log = _fake_docker(tmp)
    result = subprocess.run(
        ["bash", str(bundle / "install.sh"), *args],
        env=_env(bin_dir, log, **env), capture_output=True, text=True, timeout=60,
    )
    return result, bundle, log


class TestInstall:
    def test_installs_without_pulling_or_tagging(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, log = _install(built, tmp_path)
        assert result.returncode == 0, result.stderr + result.stdout
        calls = _calls(log)
        for name in (f"fim-one-{TAG}-amd64.tar", "postgres-16.9-amd64.tar",
                     "redis-7.4.5-amd64.tar", "node-20.19.0-amd64.tar"):
            assert f"load -i images/{name}" in calls
        assert ("compose -f docker-compose.yml -f docker-compose.offline.yml "
                "up -d --no-build") in calls
        assert not any(c.split()[0] in ("pull", "tag", "push") for c in calls)
        # How to create the first account, and to open it by the host's address.
        assert "FIM_SETUP_TOKEN" in result.stdout and "CORS_ORIGINS" in result.stdout

    def test_first_install_writes_env_with_new_keys(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, _ = _install(built, tmp_path, "--no-start")
        assert result.returncode == 0, result.stderr
        env = (bundle / ".env").read_text()
        assert env.startswith((bundle / "example.env").read_text())
        keys = {}
        for name in ("JWT_SECRET_KEY", "CREDENTIAL_ENCRYPTION_KEY", "POSTGRES_PASSWORD",
                     "FIM_SETUP_TOKEN"):
            found = re.findall(rf"^{name}=([0-9a-f]{{64}})$", env, re.M)
            assert len(found) == 1, name
            keys[name] = found[0]
        assert len(set(keys.values())) == 4
        assert "COMPOSE_PROJECT_NAME=fim-one" in env.splitlines()
        assert "COMPOSE_FILE=docker-compose.yml:docker-compose.offline.yml" in env
        assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in env
        assert stat.S_IMODE((bundle / ".env").stat().st_mode) == 0o600

    def test_existing_env_is_left_alone(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, _ = _install(built, tmp_path, "--no-start", env_file="LLM_API_KEY=mine\n",
                                     FAKE_VOLUMES="fim-one_postgres_data")
        assert result.returncode == 0, result.stderr
        assert (bundle / ".env").read_text() == "LLM_API_KEY=mine\n"

    def test_stops_before_new_keys_meet_an_old_database(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, log = _install(built, tmp_path, FAKE_VOLUMES="fim-one_postgres_data fim-one_app_secrets")
        assert result.returncode != 0
        assert "fim-one_postgres_data" in result.stderr
        assert "Copy the .env of that installation here" in result.stderr
        assert not (bundle / ".env").exists()
        assert not any(c.startswith("compose -f") for c in _calls(log))
        assert "volume ls -q --filter label=com.docker.compose.project=fim-one" in _calls(log)

    def test_stops_when_volumes_cannot_be_listed(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, log = _install(built, tmp_path, FAKE_VOLUME_LS_FAILS="1")
        assert result.returncode != 0
        assert "cannot list Docker volumes" in result.stderr
        assert not (bundle / ".env").exists()
        assert not any(c.startswith("compose -f") for c in _calls(log))

    def test_dry_run_changes_nothing(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, log = _install(built, tmp_path, "--dry-run")
        assert result.returncode == 0, result.stderr
        assert not (bundle / ".env").exists()
        assert not any(c.startswith(("load", "tag", "compose -f")) for c in _calls(log))
        assert "would run: docker load -i images/postgres-16.9-amd64.tar" in result.stdout
        assert "would run: docker compose -f docker-compose.yml" in result.stdout
        assert "JWT_SECRET_KEY=<random>" in result.stdout

    def test_damaged_bundle_is_refused(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        shutil.copytree(_bundle_dir(built), bundle)
        with (bundle / "images" / "redis-7.4.5-amd64.tar").open("a") as f:
            f.write("x")
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(bundle / "install.sh")],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0
        assert "checksum mismatch" in result.stderr
        assert not any(c.startswith("load") for c in _calls(log))

    def test_bundle_env_is_checked_before_it_is_read(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        shutil.copytree(_bundle_dir(built), bundle)
        marker = tmp_path / "ran"
        with (bundle / "bundle.env").open("a") as f:
            f.write(f"touch {marker}\n")
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(bundle / "install.sh"), "--dry-run"],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0
        assert "checksum mismatch" in result.stderr
        assert not marker.exists()

    @pytest.mark.parametrize(
        ("env", "message"),
        [
            ({"FAKE_DOCKER_ARCH": "aarch64"}, "this bundle is for amd64, the Docker host is arm64"),
            ({"FAKE_DOCKER_VERSION": "19.03.15"}, "Docker 19.03.15 is too old"),
            ({"FAKE_COMPOSE_VERSION": "2.12.2"}, "Docker Compose 2.12.2 is too old"),
            ({"FAKE_COMPOSE_VERSION": "missing"}, "Docker Compose v2 is missing"),
            ({"FAKE_DOCKER_DOWN": "1"}, "cannot reach the Docker daemon"),
        ],
    )
    def test_host_checks(self, built: tuple[Path, list[str]], tmp_path: Path,
                         env: dict[str, str], message: str) -> None:
        result, bundle, log = _install(built, tmp_path, **env)
        assert result.returncode != 0
        assert message in result.stderr
        assert not any(c.startswith(("load", "compose -f")) for c in _calls(log))
        assert not (bundle / ".env").exists()

    def test_newer_versions_pass(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, _, _ = _install(
            built, tmp_path, "--dry-run",
            FAKE_DOCKER_VERSION="28.0.0-rc.1", FAKE_COMPOSE_VERSION="v2.40.3-desktop.1",
        )
        assert result.returncode == 0, result.stderr

    def test_push_to_an_internal_registry(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, bundle, log = _install(built, tmp_path, "push", "registry.local/fim/")
        assert result.returncode == 0, result.stderr
        calls = _calls(log)
        assert [c for c in calls if c.startswith("push")] == [
            f"push registry.local/fim/fim-one:{TAG}",
            "push registry.local/fim/postgres:16-alpine",
            "push registry.local/fim/redis:7-alpine",
        ]
        assert all(c.split()[2].startswith("registry.local/fim/") for c in calls if c.startswith("tag"))
        assert not (bundle / ".env").exists()
        assert not any(c.startswith("compose") for c in calls)
        assert "--set global.imageRegistry=registry.local/fim" in result.stdout

    def test_push_needs_a_registry(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, _, _ = _install(built, tmp_path, "push")
        assert result.returncode == 2

    def test_unknown_argument(self, built: tuple[Path, list[str]], tmp_path: Path) -> None:
        result, _, _ = _install(built, tmp_path, "--bogus")
        assert result.returncode == 2


class TestComposePassesAllowPull:
    """SANDBOX_PROXY_ALLOW_PULL reaches the sandbox proxy, which has no env_file."""

    @pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
    def test_proxy_gets_the_setting(self, name: str) -> None:
        compose = yaml.safe_load((REPO / name).read_text())
        env = compose["services"]["docker-socket-proxy"]["environment"]
        # Empty when unset: the proxy then keeps its default (pulls allowed).
        assert env["SANDBOX_PROXY_ALLOW_PULL"] == "${SANDBOX_PROXY_ALLOW_PULL:-}"
