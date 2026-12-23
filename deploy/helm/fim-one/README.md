# FIM One Helm chart

Runs FIM One (API on port 8000 and web portal on port 3000, one container,
one pod) on Kubernetes, with a bundled single-replica PostgreSQL and Redis
that can be replaced by your own. The chart has no dependencies on other
charts, so it installs from this directory without network access.

Every setting is documented in [`values.yaml`](values.yaml). The chart
refuses combinations it does not support (more than one replica, a rolling
update strategy, missing keys, a forwarded-address rule that trusts
everyone) with a message saying what to set.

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

The code sandbox images are not used inside the cluster; see
[Code execution](#code-execution).

**Registry prefix.** `global.imageRegistry` is put in front of every image:
with `--set global.imageRegistry=registry.example.local/fim` the pods use
`registry.example.local/fim/fim-one:0.9.4`,
`registry.example.local/fim/postgres:16-alpine` and
`registry.example.local/fim/redis:7-alpine`. The offline bundle's
`./install.sh push registry.example.local/fim` pushes the images under
exactly these names. Private registry: create a
`kubernetes.io/dockerconfigjson` Secret and list it in
`global.imagePullSecrets`.

## Keys

`JWT_SECRET_KEY` and `CREDENTIAL_ENCRYPTION_KEY` are required, and so are
passwords for the bundled PostgreSQL and Redis. The chart does not generate
them by default: the install fails until they are given. Stored connector
credentials can only be decrypted with the `CREDENTIAL_ENCRYPTION_KEY` they
were written with, so the key has to stay the same for the life of the
database; keep it where you keep other production secrets.

Create them once, in the namespace of the release:

```bash
kubectl create namespace fim-one
kubectl -n fim-one create secret generic fim-one-keys \
  --from-literal=JWT_SECRET_KEY=$(openssl rand -hex 32) \
  --from-literal=CREDENTIAL_ENCRYPTION_KEY=$(openssl rand -hex 32) \
  --from-literal=FIM_SETUP_TOKEN=$(openssl rand -hex 16)
kubectl -n fim-one create secret generic fim-one-db \
  --from-literal=POSTGRES_PASSWORD=$(openssl rand -hex 24)
kubectl -n fim-one create secret generic fim-one-redis \
  --from-literal=REDIS_PASSWORD=$(openssl rand -hex 24)
```

and pass `--set secrets.existingSecret=fim-one-keys
--set postgresql.auth.existingSecret=fim-one-db
--set redis.auth.existingSecret=fim-one-redis`. Alternatives:
`secrets.jwtSecretKey` / `secrets.credentialEncryptionKey` (32 characters or
more), `secrets.setupToken` and `postgresql.auth.password` / `redis.auth.password` in your values
file; they are then stored in the chart's Secret `<release>-fim-one-secrets`.

`FIM_SETUP_TOKEN` is asked for on the page that creates the first
administrator; without it no account can be created. It is not used once an
administrator exists.

Passwords go into connection URLs unescaped: use letters, digits and
`- . _ ~` only, at least 16 characters (`openssl rand -hex 24` qualifies).
The chart checks values given in `values.yaml`; it cannot check a password
inside an existing Secret, so the same rule applies there.

Changing a key or password in the chart's Secret restarts the pod (a
checksum of the Secret is on the pod template). Changing an existing Secret
of your own does not: restart with
`kubectl -n fim-one rollout restart deployment/fim-one`.

**Trial installs only: `secrets.generate=true`** generates every key and
password on the first install, reads them back from the cluster on
upgrades, and keeps the Secret on `helm uninstall`. It does not work with
`helm template` or GitOps tools that render without cluster access: they
cannot read the Secret back, render new values every time, and applying
that output replaces the keys (stored credentials become unreadable, and
the database password no longer matches the database). Before moving such
an install to `secrets.existingSecret`, copy the values out:
`kubectl -n fim-one get secret fim-one-secrets -o yaml > fim-one-secrets.yaml`.

## Install

```bash
helm install fim-one ./deploy/helm/fim-one -n fim-one \
  --set global.imageRegistry=registry.example.local/fim \
  --set secrets.existingSecret=fim-one-keys \
  --set postgresql.auth.existingSecret=fim-one-db \
  --set redis.auth.existingSecret=fim-one-redis \
  --set-string config.LLM_BASE_URL=https://llm.example.local/v1 \
  --set-string config.LLM_MODEL=your-model
kubectl -n fim-one rollout status deployment/fim-one --timeout=10m
```

Settings that are not secret go under `config` (a ConfigMap); secret ones
(`LLM_API_KEY`, ...) into `fim-one-keys`, another Secret named in
`extraEnvFromSecrets`, or `secrets.env`. The names are those of
`example.env`. The first start runs every database migration and can take a
few minutes. Then open the portal and create the administrator with the
setup token (`FIM_SETUP_TOKEN`, see [Keys](#keys)).

To reach it without an Ingress:
`kubectl -n fim-one port-forward svc/fim-one 3000:3000 8000:8000`, then
<http://localhost:3000/> (opened on port 3000, the portal sends chat to port
8000 of the same host). With `ingress.enabled=true`, `/` goes to the portal
and, with `ingress.apiDirect` (default), `/api` and `/uploads` go to the API
port directly. For ingress-nginx, turn off response buffering and raise the
read timeout for chat streams (see the `ingress.annotations` comment).

## Client addresses

IP rules (Admin → Security), sign-in rate limits, the sign-in history and
the audit log use the client's address as the API sees it. The API takes it
from `X-Forwarded-For` only when the request comes from a trusted proxy
(`FORWARDED_ALLOW_IPS`, built from `forwardedFor`):

- `127.0.0.1`, the portal in the same pod, is always trusted.
- `forwardedFor.trustedProxies`: the pod network of your Ingress
  controller, e.g. `["10.244.0.0/16"]` (`kubectl get pods -o wide` in the
  controller's namespace shows its pod addresses). Needed for real client
  addresses behind an Ingress: without it every request is recorded with
  the controller's address, and an IP rule or rate limit applies to all
  users at once.
- A range that is too wide (one that includes the nodes or other workloads)
  lets anything in it claim any address: it can pass IP rules and spread
  sign-in attempts over invented addresses. `*` and ranges wider than `/8`
  (IPv4) or `/16` (IPv6) are refused; `forwardedFor.allowAny=true` allows
  any source on purpose.

`FORWARDED_ALLOW_IPS`, `WORKERS`, `CODE_EXEC_BACKEND`,
`ALLOW_LOCAL_CODE_EXEC`, `HOSTNAME`, `PORT`,
`DOCKER_HOST`, `DATABASE_URL`, `REDIS_URL`, `POSTGRES_PASSWORD` and
`REDIS_PASSWORD` are set by the chart in the container's `env`, which
takes precedence over every Secret loaded with `envFrom`; `config`,
`secrets.env` and `extraEnv` may not name them.

**Limitation: requests to the portal port (3000) can set their own
address.** The portal proxies `/api` to the API without adding the
caller's address to `X-Forwarded-For`; it passes on whatever header the
caller sent, and the API trusts the portal (`127.0.0.1`). A request that
reaches port 3000 directly therefore decides its own client address: IP
rules, the sign-in history, the audit log's addresses and per-address
sign-in limits do not hold for it. This is a limitation of the
application, not of the chart, and the Docker Compose base layout (port
3000 published on the host) has it too. What to do:

- Keep `service.type: ClusterIP` and reach FIM One only through the
  Ingress. With `ingress.apiDirect` (default), `/api` goes to port 8000
  directly and is not affected; only the pages go through port 3000.
- Restrict port 3000 with a NetworkPolicy to the Ingress controller's pods.
- Do not expose the Service as NodePort or LoadBalancer (NOTES warns when
  it is not ClusterIP).

## Upgrade

```bash
helm upgrade fim-one ./deploy/helm/fim-one -n fim-one --reuse-values \
  --set image.tag=<new version>
```

The pod is replaced with the `Recreate` strategy: the old pod stops before
the new one starts, and the new one runs `alembic upgrade head` before it
serves. **FIM One is unavailable from the old pod's stop until the new pod
is ready** (usually under a minute; longer when migrations are slow). Back
up the database before upgrading
(`kubectl -n fim-one exec statefulset/fim-one-postgresql -- pg_dump -U fim -d fim_one -Fc > fim_one.dump`).

## Uninstall

```bash
helm uninstall fim-one -n fim-one
```

This removes the workloads and services. Kept, so that a reinstall finds the
same data: the PVCs `fim-one-data` and `fim-one-uploads`
(`persistence.*.keep`), the StatefulSet claims `data-fim-one-postgresql-0`
and `data-fim-one-redis-0`, your own Secrets, and with `secrets.generate`
the chart's Secret. To remove everything: `kubectl delete namespace fim-one`
(this deletes the data).

## External database and Redis

```bash
helm install fim-one ./deploy/helm/fim-one -n fim-one \
  --set secrets.existingSecret=fim-one-keys \
  --set postgresql.enabled=false \
  --set externalDatabase.existingSecret=fim-one-dburl --set externalDatabase.existingSecretKey=DATABASE_URL \
  --set redis.enabled=false \
  --set externalRedis.existingSecret=fim-one-redisurl --set externalRedis.existingSecretKey=REDIS_URL
```

`DATABASE_URL` is a SQLAlchemy URL with the async driver,
`postgresql+asyncpg://user:password@host:5432/dbname` (the bundled
database is PostgreSQL 16). `externalDatabase.url` /
`externalRedis.url` put the URL in the chart's Secret instead. Without any
Redis the application relays stop and inject messages in-process only,
which is correct for its single process.

## Code execution

`python_exec`, `node_exec` and `shell_exec` run code in a throw-away Docker
container per call, started through a socket proxy that holds the Docker
socket. A Kubernetes pod has no Docker daemon, and this chart does not mount
the node's `docker.sock` (that would give every user of the code tools root
on the node). Isolated code execution inside the cluster is not provided.
`codeExecution.mode`:

- `disabled` (default): `CODE_EXEC_BACKEND=docker` without a daemon to
  reach. Every code run is refused with an error and nothing executes. The
  error text says "Docker CLI not found ... set CODE_EXEC_BACKEND=local";
  do not follow that advice on a shared install. Switch the three tools off
  in **Admin → Tools** (`/admin?tab=tools`) so agents do not call them.
- `local` (needs `codeExecution.acknowledgeLocal=true`):
  `CODE_EXEC_BACKEND=local`. User code runs inside the application pod, as
  the user the API process runs as. It can read and change everything the
  application can (the data volume, the vector store, every user's
  uploads), reach whatever the pod can reach (other services in the
  cluster, the cloud metadata address such as `169.254.169.254`), and affect
  the portal process, which runs as the same user. The application's own
  checks (a restricted Python builtins set, a shell word list) are not a
  security boundary. Single-user or trial installs only; add an egress
  NetworkPolicy that allows only the model endpoints, the database and
  Redis.

## Replicas

More than one application pod is not supported: the chart always creates
one (`replicaCount` other than 1 and an `updateStrategy` are refused, and so
is `config.WORKERS` other than 1, which has the same problems within a
pod). The volumes are ReadWriteOnce. What would not hold with more than one
process:

- **Migrations**: every pod runs `alembic upgrade head` when it starts, and
  nothing serialises them.
- **Cron workflows**: the scheduler runs in every process and does not
  claim a tick atomically, so a scheduled workflow can run once per process.
  The scheduler's concurrency cap (5 runs) applies per process.
- **Model settings**: the model registry is cached per process. When an
  administrator changes a model or model group, the other processes keep
  using the old settings until they restart.
- **Rate limits**: the LLM rate limiter, the workflow run limiter and the
  connector call limit (10 per minute) count per process.
- **Knowledge base overview**: the "one generation at a time" guard is per
  process; two can generate the same overview at once.
- **Knowledge base indexing**: a document is indexed inside the process that
  received the upload; one that stops mid-way leaves the document in
  "processing", and nothing picks it up again.
- **Database connector AI annotation**: the status of an annotation job is
  kept in an in-process dictionary; asking another process for it finds
  nothing.
- **Tool confirmations in chat**: the queue that pushes a pending
  confirmation into the chat stream is per process; on another process the
  stream only sees it through the slower database poll.
- **Vector store**: LanceDB files live on the volume without a lock; two
  processes writing the same knowledge base at once can race.
- **Usage metering**: usage is buffered in memory for up to 30 seconds per
  process, so a quota can be overrun by what each has not yet written.

## Persistence

`persistence.data` (`/app/data`: vector store, sandbox workspaces) and
`persistence.uploads` (`/app/uploads`) are ReadWriteOnce PVCs of 20Gi each.
Disabling either puts that directory on an emptyDir, lost whenever the pod
is replaced; the chart requires `persistence.acknowledgeEphemeral=true` for
that.

## Security defaults

- Application: runs as uid/gid 10001 (`fim`, the image's application user),
  root filesystem read-only (writable: the two volumes and emptyDirs for
  `/tmp`, `/app/tmp`, `/home/fim` and the portal's cache), all capabilities
  dropped, no privilege escalation, `RuntimeDefault` seccomp, no service
  account token, no host paths, no Docker socket.
- **The API and the portal run as the same user here.** Started as a
  non-root uid, the image's entrypoint skips its root-only steps: the key
  store (the keys come from the Secret instead) and the switch to a separate
  user (`fimweb`) for the portal. Consequences: code execution in the portal
  process (a Next.js vulnerability, for instance) can rewrite uploaded files
  and the vector store and plant code in the shared home directory's caches
  (`/home/fim`, used by stdio MCP servers that run `npx` / `uvx`), which the
  API later runs; with `codeExecution.mode=local`, user code can tamper
  with the portal process. The Docker Compose deployment starts the
  entrypoint as root and does not have this difference: the portal runs as
  `fimweb` (uid 10002), which can read the API's files (uploads, the vector
  store) but cannot change them.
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
