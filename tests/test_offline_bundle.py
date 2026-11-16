"""The offline bundle carries every image the services run, and its installer
never reaches for the network.

``scripts/build-offline-bundle.sh`` saves the images, compose files, the
Helm chart and ``deploy/offline/install.sh`` into one directory with
``SHA256SUMS``; ``install.sh`` checks the host, verifies the checksums, loads
the images, writes a first ``.env`` and starts compose. Both run here
against a stand-in ``docker`` that records its arguments, so nothing is
built, loaded or started.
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
INSTALL_SCRIPT = REPO / "deploy" / "offline" / "install.sh"
TAG = "9.9.9"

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
        "LC_ALL": "C",
    }
    env.update(extra)
    return env


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _third_party_images() -> list[str]:
    text = BUNDLE_SCRIPT.read_text()
    block = re.search(r"THIRD_PARTY_IMAGES=\((.*?)\)", text, re.S)
    assert block is not None
    return re.findall(r'"([^"]+)"', block.group(1))


@pytest.fixture(scope="module")
def built_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One bundle made with the stand-in docker; tests copy it."""
    tmp = tmp_path_factory.mktemp("bundle")
    bin_dir, log = _fake_docker(tmp)
    out = tmp / "out"
    result = subprocess.run(
        ["bash", str(BUNDLE_SCRIPT), "--platform", "amd64", "--tag", TAG,
         "--out", str(out), "--skip-build"],
        env=_env(bin_dir, log), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return out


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
        values = yaml.safe_load(
            (REPO / "deploy" / "helm" / "fim-one" / "values.yaml").read_text()
        )
        for component in ("postgresql", "redis"):
            image = values[component]["image"]
            assert f"{image['repository']}:{image['tag']}" in _third_party_images()


class TestBuildBundle:
    def test_dry_run_changes_nothing(self, tmp_path: Path) -> None:
        bin_dir, log = _fake_docker(tmp_path)
        out = tmp_path / "out"
        result = subprocess.run(
            ["bash", str(BUNDLE_SCRIPT), "--platform", "arm64", "--tag", TAG,
             "--out", str(out), "--dry-run"],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert not out.exists()
        assert not any(c.startswith(("save", "pull")) for c in _calls(log))
        for ref in [f"fim-one:{TAG}-arm64", "fim-sandbox:python-arm64", *_third_party_images()]:
            assert ref in result.stdout
        assert "build-images.sh --platform arm64" in result.stdout

    def test_bundle_contents(self, built_bundle: Path) -> None:
        bundle = built_bundle / f"fim-one-offline-{TAG}-amd64"
        for name in ("docker-compose.yml", "docker-compose.offline.yml", "example.env",
                     "install.sh", "bundle.env", "images.txt", "SHA256SUMS",
                     "helm/fim-one/Chart.yaml", "helm/fim-one/values.yaml"):
            assert (bundle / name).is_file(), name
        assert os.access(bundle / "install.sh", os.X_OK)
        offline = (bundle / "docker-compose.offline.yml").read_text()
        assert f"fim-one:{TAG}" in offline and "__FIM_ONE_TAG__" not in offline
        assert (bundle / "bundle.env").read_text() == f"BUNDLE_TAG={TAG}\nBUNDLE_ARCH=amd64\n"

        listed = [line.split() for line in (bundle / "images.txt").read_text().splitlines()
                  if not line.startswith("#")]
        refs = [row[0] for row in listed]
        assert refs == [f"fim-one:{TAG}-amd64", "fim-sandbox:python-amd64", *_third_party_images()]
        for row in listed:
            assert (bundle / "images" / row[1]).is_file()
            assert row[2] == "amd64"
        versions = {row[0]: row[3] for row in listed}
        assert versions["postgres:16-alpine"] == "16.9"
        assert versions["redis:7-alpine"] == "7.4.5"
        assert versions["node:20-slim"] == "20.19.0"

    def test_checksums_cover_every_file(self, built_bundle: Path) -> None:
        bundle = built_bundle / f"fim-one-offline-{TAG}-amd64"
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

    def test_archive_and_its_checksum(self, built_bundle: Path) -> None:
        archive = built_bundle / f"fim-one-offline-{TAG}-amd64.tar"
        digest = (built_bundle / f"{archive.name}.sha256").read_text().split()[0]
        assert _sha256(archive) == digest

    def test_refuses_an_image_of_the_wrong_architecture(self, tmp_path: Path) -> None:
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(BUNDLE_SCRIPT), "--platform", "amd64", "--tag", TAG,
             "--out", str(tmp_path / "out"), "--skip-build"],
            env=_env(bin_dir, log, FAKE_IMAGE_ARCH="arm64"),
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0
        assert "not amd64" in result.stderr

    def test_rejects_unknown_platform(self, tmp_path: Path) -> None:
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(BUNDLE_SCRIPT), "--platform", "s390x", "--dry-run"],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 2


def _install(bundle_src: Path, tmp: Path, *args: str, **env: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bundle = tmp / "bundle"
    shutil.copytree(bundle_src / f"fim-one-offline-{TAG}-amd64", bundle)
    bin_dir, log = _fake_docker(tmp)
    result = subprocess.run(
        ["bash", str(bundle / "install.sh"), *args],
        env=_env(bin_dir, log, **env), capture_output=True, text=True, timeout=60,
    )
    return result, bundle, log


class TestInstall:
    def test_installs_without_pulling(self, built_bundle: Path, tmp_path: Path) -> None:
        result, bundle, log = _install(built_bundle, tmp_path)
        assert result.returncode == 0, result.stderr + result.stdout
        calls = _calls(log)
        for name in ("fim-one-9.9.9-amd64.tar", "postgres-16-alpine.tar",
                     "redis-7-alpine.tar", "node-20-slim.tar"):
            assert f"load -i images/{name}" in calls
        assert f"tag fim-one:{TAG}-amd64 fim-one:{TAG}" in calls
        assert "tag fim-sandbox:python-amd64 fim-sandbox:python" in calls
        assert ("compose -f docker-compose.yml -f docker-compose.offline.yml "
                "up -d --no-build") in calls
        assert not any("pull" in c.split() for c in calls)

    def test_first_install_writes_env_with_new_keys(self, built_bundle: Path, tmp_path: Path) -> None:
        result, bundle, _ = _install(built_bundle, tmp_path, "--no-start")
        assert result.returncode == 0, result.stderr
        env = (bundle / ".env").read_text()
        assert env.startswith((bundle / "example.env").read_text())
        keys = {}
        for name in ("JWT_SECRET_KEY", "CREDENTIAL_ENCRYPTION_KEY", "POSTGRES_PASSWORD"):
            found = re.findall(rf"^{name}=([0-9a-f]{{64}})$", env, re.M)
            assert len(found) == 1, name
            keys[name] = found[0]
        assert len(set(keys.values())) == 3
        assert "COMPOSE_FILE=docker-compose.yml:docker-compose.offline.yml" in env
        assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in env
        assert stat.S_IMODE((bundle / ".env").stat().st_mode) == 0o600

    def test_existing_env_is_left_alone(self, built_bundle: Path, tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        shutil.copytree(built_bundle / f"fim-one-offline-{TAG}-amd64", bundle)
        (bundle / ".env").write_text("LLM_API_KEY=mine\n")
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(bundle / "install.sh"), "--no-start"],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert (bundle / ".env").read_text() == "LLM_API_KEY=mine\n"

    def test_dry_run_changes_nothing(self, built_bundle: Path, tmp_path: Path) -> None:
        result, bundle, log = _install(built_bundle, tmp_path, "--dry-run")
        assert result.returncode == 0, result.stderr
        assert not (bundle / ".env").exists()
        assert not any(c.startswith(("load", "tag", "compose -f")) for c in _calls(log))
        assert "would run: docker load -i images/postgres-16-alpine.tar" in result.stdout
        assert "would run: docker compose -f docker-compose.yml" in result.stdout
        assert "JWT_SECRET_KEY=<random>" in result.stdout

    def test_damaged_bundle_is_refused(self, built_bundle: Path, tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        shutil.copytree(built_bundle / f"fim-one-offline-{TAG}-amd64", bundle)
        with (bundle / "images" / "redis-7-alpine.tar").open("a") as f:
            f.write("x")
        bin_dir, log = _fake_docker(tmp_path)
        result = subprocess.run(
            ["bash", str(bundle / "install.sh")],
            env=_env(bin_dir, log), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0
        assert "checksum mismatch" in result.stderr
        assert not any(c.startswith("load") for c in _calls(log))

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
    def test_host_checks(self, built_bundle: Path, tmp_path: Path, env: dict[str, str], message: str) -> None:
        result, bundle, log = _install(built_bundle, tmp_path, **env)
        assert result.returncode != 0
        assert message in result.stderr
        assert not any(c.startswith(("load", "compose -f")) for c in _calls(log))
        assert not (bundle / ".env").exists()

    def test_newer_versions_pass(self, built_bundle: Path, tmp_path: Path) -> None:
        result, _, _ = _install(
            built_bundle, tmp_path, "--dry-run",
            FAKE_DOCKER_VERSION="28.0.0-rc.1", FAKE_COMPOSE_VERSION="v2.40.3-desktop.1",
        )
        assert result.returncode == 0, result.stderr

    def test_push_to_an_internal_registry(self, built_bundle: Path, tmp_path: Path) -> None:
        result, bundle, log = _install(built_bundle, tmp_path, "push", "registry.local/fim/")
        assert result.returncode == 0, result.stderr
        calls = _calls(log)
        for target in (f"registry.local/fim/fim-one:{TAG}", "registry.local/fim/fim-sandbox:python",
                       "registry.local/fim/postgres:16-alpine", "registry.local/fim/redis:7-alpine"):
            assert f"push {target}" in calls
        assert not (bundle / ".env").exists()
        assert not any(c.startswith("compose") for c in calls)
        assert "--set global.imageRegistry=registry.local/fim" in result.stdout

    def test_push_needs_a_registry(self, built_bundle: Path, tmp_path: Path) -> None:
        result, _, _ = _install(built_bundle, tmp_path, "push")
        assert result.returncode == 2

    def test_unknown_argument(self, built_bundle: Path, tmp_path: Path) -> None:
        result, _, _ = _install(built_bundle, tmp_path, "--bogus")
        assert result.returncode == 2


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
class TestChartRenders:
    """Rendered only where helm is on PATH (CI images, workstations)."""

    CHART = REPO / "deploy" / "helm" / "fim-one"

    def _template(self, *sets: str) -> subprocess.CompletedProcess[str]:
        args = ["helm", "template", "t", str(self.CHART)]
        for s in sets:
            args += ["--set", s]
        return subprocess.run(args, capture_output=True, text=True, timeout=60)

    def test_default_render(self) -> None:
        result = self._template()
        assert result.returncode == 0, result.stderr
        docs = [d for d in yaml.safe_load_all(result.stdout) if d]
        kinds = sorted(d["kind"] for d in docs)
        assert kinds.count("StatefulSet") == 2
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        pod = deployment["spec"]["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        assert pod["securityContext"]["runAsNonRoot"] is True
        assert not any("hostPath" in v for v in pod["volumes"])
        assert "docker.sock" not in result.stdout

    def test_replicas_need_shared_volumes(self) -> None:
        result = self._template("replicaCount=2")
        assert result.returncode != 0
        assert "ReadWriteMany" in result.stderr
