"""The Helm chart renders the same thing twice, and refuses what it does not support.

No key is generated unless asked for, one pod runs with the Recreate
strategy, forwarded client addresses are believed only from 127.0.0.1 and
the configured proxies, and code execution never gets a Docker socket.
Rendered only where ``helm`` is on PATH.
"""

from __future__ import annotations

import importlib
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

# PyYAML ships no type information; loaded as a plain module.
yaml = importlib.import_module("yaml")

CHART = Path(__file__).resolve().parents[1] / "deploy" / "helm" / "fim-one"

KEYS = (
    "secrets.existingSecret=keys",
    "postgresql.auth.password=pgpassword0123456",
    "redis.auth.password=redispassword0123",
)


def _template(*sets: str) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "t", str(CHART)]
    for s in sets:
        args += ["--set", s]
    return subprocess.run(args, capture_output=True, text=True, timeout=120)


def _docs(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _kind(docs: list[dict[str, Any]], kind: str, name_part: str = "") -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and name_part in d["metadata"]["name"])


def _app_env(docs: list[dict[str, Any]]) -> dict[str, str]:
    """The application container's literal `env` values."""
    container = _kind(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e["value"] for e in container["env"] if "value" in e}


def _strict_load_all(text: str) -> list[Any]:
    """yaml.safe_load_all, but a mapping with a repeated key is an error."""
    loader_cls: Any = type("StrictLoader", (yaml.SafeLoader,), {})

    def mapping(loader: Any, node: Any) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node)
            if key in seen:
                raise ValueError(f"duplicate key {key!r}")
            seen.add(key)
        return dict(loader.construct_mapping(node))

    loader_cls.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    return [d for d in yaml.load_all(text, Loader=loader_cls) if d]


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
class TestChartRenders:
    def test_two_renders_are_identical(self) -> None:
        first, second = _template(*KEYS), _template(*KEYS)
        assert first.returncode == 0, first.stderr
        assert first.stdout == second.stdout

    def test_default_render(self) -> None:
        docs = _docs(_template(*KEYS))
        assert sorted(d["kind"] for d in docs).count("StatefulSet") == 2
        deployment = _kind(docs, "Deployment")
        assert deployment["spec"]["replicas"] == 1
        assert deployment["spec"]["strategy"] == {"type": "Recreate"}
        pod = deployment["spec"]["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        assert pod["securityContext"]["runAsNonRoot"] is True
        assert not any("hostPath" in v for v in pod["volumes"])
        assert "checksum/secret" in deployment["spec"]["template"]["metadata"]["annotations"]
        env = _app_env(docs)
        assert env["FORWARDED_ALLOW_IPS"] == "127.0.0.1"
        assert env["WORKERS"] == "1"
        assert env["CODE_EXEC_BACKEND"] == "docker"
        assert env["ALLOW_LOCAL_CODE_EXEC"] == "false"
        assert env["DOCKER_HOST"] == ""
        secret = _kind(docs, "Secret")
        assert "annotations" not in secret["metadata"]
        assert "JWT_SECRET_KEY" not in secret["stringData"]
        for pvc in (d for d in docs if d["kind"] == "PersistentVolumeClaim"):
            assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]

    def test_secret_change_rolls_the_pod(self) -> None:
        def checksum(*sets: str) -> str:
            deployment = _kind(_docs(_template(*KEYS, *sets)), "Deployment")
            return str(deployment["spec"]["template"]["metadata"]["annotations"]["checksum/secret"])
        assert checksum() != checksum("postgresql.auth.password=anotherpassword012")

    def test_trusted_proxies_extend_the_forwarded_list(self) -> None:
        docs = _docs(_template(*KEYS, "forwardedFor.trustedProxies[0]=10.244.0.0/16"))
        assert _app_env(docs)["FORWARDED_ALLOW_IPS"] == "127.0.0.1,10.244.0.0/16"

    def test_allow_any_forwarded_is_explicit(self) -> None:
        result = _template(*KEYS, "forwardedFor.allowAny=true")
        assert _app_env(_docs(result))["FORWARDED_ALLOW_IPS"] == "*"

    def test_local_code_execution_is_let_through_by_the_image(self) -> None:
        env = _app_env(_docs(_template(
            *KEYS, "codeExecution.mode=local", "codeExecution.acknowledgeLocal=true"
        )))
        assert (env["CODE_EXEC_BACKEND"], env["ALLOW_LOCAL_CODE_EXEC"]) == ("local", "true")

    def test_the_setup_token_reaches_the_application(self) -> None:
        given = _kind(_docs(_template(*KEYS, "secrets.setupToken=once")), "Secret")
        assert given["stringData"]["FIM_SETUP_TOKEN"] == "once"
        generated = _kind(_docs(_template("secrets.generate=true")), "Secret")
        assert re.fullmatch(r"[0-9a-f]{64}", generated["stringData"]["FIM_SETUP_TOKEN"])

    def test_generate_is_opt_in_and_kept(self) -> None:
        docs = _docs(_template("secrets.generate=true"))
        secret = _kind(docs, "Secret")
        assert secret["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
        assert re.fullmatch(r"[0-9a-f]{64}", secret["stringData"]["CREDENTIAL_ENCRYPTION_KEY"])

    def test_existing_password_secrets(self) -> None:
        docs = _docs(_template("secrets.existingSecret=keys", "postgresql.auth.existingSecret=pg",
                               "redis.auth.existingSecret=rd"))
        refs = {
            e["name"]: e["valueFrom"]["secretKeyRef"]["name"]
            for e in _kind(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]["env"]
            if "valueFrom" in e
        }
        assert refs == {"POSTGRES_PASSWORD": "pg", "REDIS_PASSWORD": "rd"}
        assert _kind(docs, "Secret")["stringData"] is None

    @pytest.mark.parametrize(
        ("sets", "message"),
        [
            ((), "not generated by default"),
            (("secrets.existingSecret=", "secrets.jwtSecretKey=" + "x" * 40), "not generated by default"),
            (("replicaCount=2",), "more than one application pod is not supported"),
            (("updateStrategy.type=RollingUpdate",), "updateStrategy is not configurable"),
            (("config.WORKERS=2",), "config.WORKERS is set by the chart"),
            (("config.WORKERS=1",), "config.WORKERS is set by the chart"),
            (("config.FORWARDED_ALLOW_IPS=*",), "config.FORWARDED_ALLOW_IPS is set by the chart"),
            (("forwardedFor.trustedProxies[0]=0.0.0.0/0",), "wider than /8"),
            (("forwardedFor.trustedProxies[0]=0.0.0.0/1", "forwardedFor.trustedProxies[1]=128.0.0.0/1"),
             "wider than /8"),
            (("forwardedFor.trustedProxies[0]=10.0.0.0/7",), "wider than /8"),
            (("forwardedFor.trustedProxies[0]=::0/0",), "wider than /16"),
            (("forwardedFor.trustedProxies[0]=fd00::/15",), "wider than /16"),
            (("forwardedFor.trustedProxies[0]=*",), "is not an address or CIDR range"),
            (("forwardedFor.trustedProxies[0]=any",), "is not an address or CIDR range"),
            (("secrets.env.FORWARDED_ALLOW_IPS=*",), "secrets.env.FORWARDED_ALLOW_IPS is set by the chart"),
            (("secrets.env.CODE_EXEC_BACKEND=local",), "secrets.env.CODE_EXEC_BACKEND is set by the chart"),
            (("secrets.env.WORKERS=4",), "secrets.env.WORKERS is set by the chart"),
            (("extraEnv[0].name=CODE_EXEC_BACKEND", "extraEnv[0].value=local"),
             "extraEnv CODE_EXEC_BACKEND is set by the chart"),
            (("extraEnv[0].name=FORWARDED_ALLOW_IPS", "extraEnv[0].value=*"),
             "extraEnv FORWARDED_ALLOW_IPS is set by the chart"),
            (("extraEnv[0].name=DOCKER_HOST", "extraEnv[0].value=tcp://x:2375"),
             "extraEnv DOCKER_HOST is set by the chart"),
            (("config.HOSTNAME=x",), "config.HOSTNAME is set by the chart"),
            (("persistence.data.accessModes={ReadWriteMany}",), "accessModes is not configurable"),
            (("config.DATABASE_URL=x",), "config.DATABASE_URL is set by the chart"),
            (("codeExecution.mode=proxy",), "must be disabled or local"),
            (("codeExecution.mode=local",), "acknowledgeLocal"),
            (("persistence.uploads.enabled=false",), "acknowledgeEphemeral"),
            (("postgresql.auth.password=short",), "at least 16 letters"),
            (("redis.auth.password=has@at-sign-0123456",), "at least 16 letters"),
            (("redis.auth.password=",), "redis.auth.password or redis.auth.existingSecret is required"),
            (("secrets.existingSecret=", "secrets.jwtSecretKey=short", "secrets.credentialEncryptionKey=short"),
             "at least 32 characters"),
        ],
    )
    def test_refused_combinations(self, sets: tuple[str, ...], message: str) -> None:
        result = _template(*KEYS, *sets) if sets else _template()
        assert result.returncode != 0
        assert message in result.stderr

    def test_no_docker_socket_anywhere(self) -> None:
        result = _template(*KEYS, "codeExecution.mode=local", "codeExecution.acknowledgeLocal=true")
        assert result.returncode == 0, result.stderr
        assert "docker.sock" not in result.stdout
        assert _app_env(_docs(result))["DOCKER_HOST"] == ""

    def test_no_duplicate_keys(self) -> None:
        result = _template(*KEYS, "config.LOG_LEVEL=DEBUG")
        assert result.returncode == 0, result.stderr
        docs = _strict_load_all(result.stdout)
        assert _kind(docs, "ConfigMap")["data"] == {
            "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LOG_LEVEL": "DEBUG",
        }

    def test_chart_settings_win_over_every_secret(self) -> None:
        """`env` beats envFrom: no Secret, not even one of the user's, can change these."""
        docs = _docs(_template(*KEYS, "extraEnvFromSecrets[0]=more"))
        container = _kind(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
        assert [s["secretRef"]["name"] for s in container["envFrom"] if "secretRef" in s] == [
            "t-fim-one-secrets", "keys", "more",
        ]
        names = [e["name"] for e in container["env"]]
        for name in ("WORKERS", "FORWARDED_ALLOW_IPS", "CODE_EXEC_BACKEND", "HOSTNAME", "PORT",
                     "DOCKER_HOST", "DATABASE_URL", "REDIS_URL"):
            assert name in names, name

    def test_narrow_ranges_and_hosts_are_accepted(self) -> None:
        docs = _docs(_template(*KEYS, "forwardedFor.trustedProxies[0]=10.0.0.0/8",
                               "forwardedFor.trustedProxies[1]=fd00::/16",
                               "forwardedFor.trustedProxies[2]=192.168.1.10"))
        assert _app_env(docs)["FORWARDED_ALLOW_IPS"] == "127.0.0.1,10.0.0.0/8,fd00::/16,192.168.1.10"


def test_notes_warn_when_the_service_is_exposed() -> None:
    """NOTES are only rendered by `helm install`, which needs a cluster here; read the template."""
    notes = (CHART / "templates" / "NOTES.txt").read_text()
    assert '{{- if ne .Values.service.type "ClusterIP" }}' in notes
    assert "WARNING: service.type={{ .Values.service.type }} exposes the portal port (3000)" in notes
