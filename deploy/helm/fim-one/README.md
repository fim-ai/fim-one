# FIM One Helm chart

Runs FIM One (API on port 8000 and web portal on port 3000, one container) on
Kubernetes, with a bundled single-replica PostgreSQL and Redis that can be
replaced by your own. The chart has no dependencies on other charts, so it
installs from this directory without network access.

Every setting is documented in [`values.yaml`](values.yaml).

## Images

The application image is not published to a public registry. Build it with
`scripts/build-images.sh` or take it from the offline bundle
(`scripts/build-offline-bundle.sh`, see `docs/deployment/offline-install.mdx`),
then push it to a registry your cluster can pull from:

| Image | Used by | Default reference |
|---|---|---|
| `fim-one:<appVersion>` | application | `fim-one:0.9.4` |
| `postgres:16-alpine` | bundled PostgreSQL | `postgres:16-alpine` |
| `redis:7-alpine` | bundled Redis | `redis:7-alpine` |

`fim-sandbox:python` and `node:20-slim` (code execution) are not used inside
the cluster; see [Code execution](#code-execution).

**Registry prefix.** `global.imageRegistry` is put in front of every image:
with `--set global.imageRegistry=registry.example.local/fim` the pods use
`registry.example.local/fim/fim-one:0.9.4`,
`registry.example.local/fim/postgres:16-alpine` and
`registry.example.local/fim/redis:7-alpine`. The offline bundle's
`./install.sh push registry.example.local/fim` tags and pushes the images
under exactly these names. Private registry: create a
`kubernetes.io/dockerconfigjson` Secret and list it in
`global.imagePullSecrets`.

## Install

```bash
kubectl create namespace fim-one
helm install fim-one ./deploy/helm/fim-one -n fim-one \
  --set global.imageRegistry=registry.example.local/fim \
  --set-string secrets.env.LLM_API_KEY=sk-... \
  --set-string config.LLM_BASE_URL=https://llm.example.local/v1 \
  --set-string config.LLM_MODEL=your-model
kubectl -n fim-one rollout status deployment/fim-one --timeout=10m
```

Settings that are not secret go under `config` (a ConfigMap); secret ones
under `secrets.env` or, better, in a Secret of your own named in
`secrets.existingSecret` or `extraEnvFromSecrets`. The names are those of
`example.env`. The first start runs every database migration and can take a
few minutes; the first account registered becomes the administrator.

To reach it without an Ingress:
`kubectl -n fim-one port-forward svc/fim-one 3000:3000`, then
<http://localhost:3000/>. With `ingress.enabled=true`, `/` goes to the portal
and, with `ingress.apiDirect` (default), `/api` and `/uploads` go to the API
port directly. For ingress-nginx, turn off response buffering and raise the
read timeout for chat streams (see the `ingress.annotations` comment).

### Keys

`JWT_SECRET_KEY` and `CREDENTIAL_ENCRYPTION_KEY` are required. Either:

- put them in a Secret of your own and set `secrets.existingSecret`
  (recommended for production), or
- let the chart generate them on the first install. They are stored in the
  Secret `<release>-fim-one-secrets` together with the generated PostgreSQL
  and Redis passwords; upgrades read them back from the cluster, and the
  Secret is kept on `helm uninstall` (`helm.sh/resource-policy: keep`).

Stored connector credentials can only be decrypted with the
`CREDENTIAL_ENCRYPTION_KEY` they were written with, so back the Secret up:
`kubectl -n fim-one get secret fim-one-secrets -o yaml > fim-one-secrets.yaml`.
`helm template` cannot read the cluster and renders new random values every
time: do not apply its output over a running release (GitOps tools that
render with `helm template` need `secrets.existingSecret` and
`postgresql.auth.existingSecret`).

## Upgrade

```bash
helm upgrade fim-one ./deploy/helm/fim-one -n fim-one --reuse-values \
  --set image.tag=<new version>
```

The default update strategy is `Recreate`: the old pod stops before the new
one starts, and the new pod runs `alembic upgrade head` before serving. Back
up the database before upgrading
(`kubectl -n fim-one exec statefulset/fim-one-postgresql -- pg_dump -U fim -d fim_one -Fc > fim_one.dump`).

## Uninstall

```bash
helm uninstall fim-one -n fim-one
```

This removes the workloads and services. Kept, so that a reinstall finds the
same data and keys: the Secret `fim-one-secrets`, the PVCs `fim-one-data` and
`fim-one-uploads` (`persistence.*.keep`), and the StatefulSet claims
`data-fim-one-postgresql-0` and `data-fim-one-redis-0`. To remove everything:
`kubectl delete namespace fim-one` (this deletes the data).

## External database and Redis

```bash
helm install fim-one ./deploy/helm/fim-one -n fim-one \
  --set postgresql.enabled=false \
  --set externalDatabase.existingSecret=fim-one-db --set externalDatabase.existingSecretKey=DATABASE_URL \
  --set redis.enabled=false \
  --set externalRedis.existingSecret=fim-one-redis --set externalRedis.existingSecretKey=REDIS_URL
```

`DATABASE_URL` is a SQLAlchemy URL with the async driver,
`postgresql+asyncpg://user:password@host:5432/dbname` (the bundled
database is PostgreSQL 16). `externalDatabase.url` /
`externalRedis.url` put the URL in the chart's Secret instead. Without any
Redis the application relays stop and inject messages in-process only, which
is correct with one replica.

## Code execution

`python_exec`, `node_exec` and `shell_exec` run code in a throw-away Docker
container per call, started through a socket proxy (`docker_proxy.py`) that
holds the Docker socket. A Kubernetes pod has no Docker daemon, and this chart
does not mount the node's `docker.sock` (that would give every user of the
code tools root on the node). `codeExecution.mode`:

- `disabled` (default): `CODE_EXEC_BACKEND=docker` without a daemon to
  reach. Every code run is refused with an error and nothing executes. The
  error text says "Docker CLI not found ... set CODE_EXEC_BACKEND=local";
  do not follow that advice on a shared install. Switch the three tools off
  in **Admin → Tools** (`/admin?tab=tools`) so agents do not call
  them.
- `local`: `CODE_EXEC_BACKEND=local`. Code runs inside the application pod as
  the application's user. It can read and change everything the application
  can: the data volume and every user's uploads. Single-user or trial
  installs only.
- `proxy`: the sandboxed backend through a sandbox proxy that runs on a
  Docker host outside the cluster. What that needs:
  - a Docker host running the `docker-socket-proxy` service of
    `docker-compose.yml` with `fim-sandbox:python` and `node:20-slim` loaded,
    its port 2375 reachable from the pods (and from nothing else), and its
    `SANDBOX_PROXY_CLIENT_HOSTS` set to the address the pods connect from;
  - the same token on both sides: `SANDBOX_PROXY_TOKEN` on the proxy, a
    Secret named in `codeExecution.proxy.tokenSecret` for the chart;
  - the application's `/app/data` volume visible on that Docker host (e.g.
    the same NFS export), with `codeExecution.proxy.hostDataDir` set to its
    path there: the proxy mounts `<hostDataDir>/sandbox/<id>/workspace` into
    each sandbox.

  This layout has not been tested. A sandbox inside the cluster (a
  per-run Pod, gVisor or Kata) would need a new backend in the application.

## Replicas

Keep `replicaCount: 1` (the default). The chart lets you raise it (it then
requires ReadWriteMany volumes and Redis), but these do not hold with more
than one pod:

- **Migrations**: every pod runs `alembic upgrade head` when it starts, and
  nothing serialises them. Scale to 1 before an upgrade that brings
  migrations, upgrade, then scale up.
- **Cron workflows**: the scheduler runs in every pod and does not claim a
  tick atomically, so a scheduled workflow can run once per pod. The
  scheduler's concurrency cap (5 runs) applies per pod.
- **Model settings**: the model registry is cached per process. When an
  administrator changes a model or model group, the other pods keep using
  the old settings until they restart.
- **Rate limits**: the LLM rate limiter, the workflow run limiter and the
  connector call limit (10 per minute) count per pod, so the effective
  limit is N times the setting.
- **Knowledge base overview**: the "one generation at a time" guard is per
  pod; two pods can generate the same overview at once.
- **Knowledge base indexing**: a document is indexed inside the pod that
  received the upload. A pod that is stopped mid-way leaves the document in
  "processing"; nothing picks it up again. (Also true with one pod, but
  rolling updates make it more frequent.)
- **Vector store**: LanceDB files live on the shared volume without a lock.
  Two pods writing the same knowledge base at once can race; whether its
  commits are safe depends on the ReadWriteMany storage (NFS, CephFS and
  cloud file systems differ).
- **Usage metering**: usage is buffered in memory for up to 30 seconds per
  pod, so a quota can be overrun by what each pod has not yet written.

Correct across pods: sign-in rate limits and verification codes (database),
audit retention (PostgreSQL advisory lock), workflow run recovery and cancel
(heartbeats in the database), confirmation expiry, stop / inject of a
running chat turn (Redis).

`config.WORKERS` (uvicorn processes per pod) has the same limitations as
more replicas.

## Security defaults

- Application: runs as uid/gid 10001 (`fim`, the image's application user),
  root filesystem read-only (writable: the two volumes and emptyDirs for
  `/tmp`, `/app/tmp`, `/home/fim` and the portal's cache), all capabilities
  dropped, no privilege escalation, `RuntimeDefault` seccomp, no service
  account token, no host paths, no Docker socket. Running as a non-root uid
  makes the image's entrypoint skip its root-only steps (the key store,
  the switch between the API's and the portal's users): the keys come from
  the Secret, and the API and the portal run as the same user.
- PostgreSQL runs as uid 70 and Redis as uid 999 (the alpine images' users),
  read-only root filesystems, all capabilities dropped. Redis requires a
  password.
- Not included: NetworkPolicies, PodDisruptionBudgets, a
  HorizontalPodAutoscaler.

## Probes and resources

- Startup: TCP on the portal port, up to 10 minutes (first-start
  migrations). Liveness: TCP on the API port. Readiness: `GET /api/version`
  through the portal (portal, API and database).
- Requests / limits: application 250m / 2 CPU, 512Mi / 2Gi; PostgreSQL
  100m / 1 CPU, 128Mi / 512Mi; Redis 50m / 500m, 64Mi / 256Mi.
- Storage: `data` 20Gi, `uploads` 20Gi, PostgreSQL 10Gi, Redis 1Gi.
