{{/* Chart name. */}}
{{- define "fim-one.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Full name: <release>-fim-one, or fullnameOverride. */}}
{{- define "fim-one.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "fim-one.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "fim-one.labels" -}}
helm.sh/chart: {{ include "fim-one.chart" . }}
app.kubernetes.io/name: {{ include "fim-one.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/* Selector labels; call with (dict "ctx" $ "component" "app"). */}}
{{- define "fim-one.selectorLabels" -}}
app.kubernetes.io/name: {{ include "fim-one.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/* Image reference; call with (dict "ctx" $ "image" .Values.image "defaultTag" "..."). */}}
{{- define "fim-one.image" -}}
{{- $registry := .ctx.Values.global.imageRegistry | default .image.registry -}}
{{- $tag := .image.tag | default .defaultTag -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" (trimSuffix "/" $registry) .image.repository $tag -}}
{{- else -}}
{{- printf "%s:%s" .image.repository $tag -}}
{{- end -}}
{{- end }}

{{- define "fim-one.imagePullSecrets" -}}
{{- with .Values.global.imagePullSecrets }}
imagePullSecrets:
{{- range . }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end }}

{{- define "fim-one.secretName" -}}
{{- printf "%s-secrets" (include "fim-one.fullname" .) }}
{{- end }}

{{- define "fim-one.postgresql.fullname" -}}
{{- printf "%s-postgresql" (include "fim-one.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "fim-one.redis.fullname" -}}
{{- printf "%s-redis" (include "fim-one.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
A generated value (secrets.generate only) that survives upgrades: the value
already stored under <key> in the chart's Secret when the release exists,
else a new random one. Call with (dict "ctx" $ "key" "NAME" "hex" true).
*/}}
{{- define "fim-one.keptSecret" -}}
{{- $existing := lookup "v1" "Secret" .ctx.Release.Namespace (include "fim-one.secretName" .ctx) -}}
{{- if and $existing $existing.data (hasKey $existing.data .key) -}}
{{- index $existing.data .key | b64dec -}}
{{- else if .hex -}}
{{- randAlphaNum 64 | sha256sum -}}
{{- else -}}
{{- randAlphaNum 32 -}}
{{- end -}}
{{- end }}

{{/* A value given in values.yaml, or a generated one with secrets.generate.
Call with (dict "ctx" $ "value" "..." "key" "NAME" "hex" bool). */}}
{{- define "fim-one.secretValue" -}}
{{- if .value -}}
{{- .value -}}
{{- else -}}
{{- include "fim-one.keptSecret" (dict "ctx" .ctx "key" .key "hex" .hex) -}}
{{- end -}}
{{- end }}

{{/* Where a password comes from: (secret name, key). Call with (dict "ctx" $ "auth" .Values.x.auth "key" "NAME"). */}}
{{- define "fim-one.passwordSecret" -}}
{{- if .auth.existingSecret -}}
{{ .auth.existingSecret }}
{{- else -}}
{{ include "fim-one.secretName" .ctx }}
{{- end -}}
{{- end }}

{{- define "fim-one.passwordKey" -}}
{{- if .auth.existingSecret -}}
{{ .auth.secretKey }}
{{- else -}}
{{ .key }}
{{- end -}}
{{- end }}

{{/* FORWARDED_ALLOW_IPS: the portal in the pod, plus the configured proxies. */}}
{{- define "fim-one.forwardedAllowIps" -}}
{{- if .Values.forwardedFor.allowAny -}}
*
{{- else -}}
{{- join "," (prepend .Values.forwardedFor.trustedProxies "127.0.0.1") -}}
{{- end -}}
{{- end }}

{{/*
Settings the chart decides. They are set in the container's `env`, which
takes precedence over every `envFrom` source (the chart's Secret,
secrets.existingSecret, extraEnvFromSecrets), and may not be given in
config, secrets.env or extraEnv.
*/}}
{{- define "fim-one.reservedEnv" -}}
FORWARDED_ALLOW_IPS WORKERS CODE_EXEC_BACKEND ALLOW_LOCAL_CODE_EXEC HOSTNAME PORT DOCKER_HOST DATABASE_URL REDIS_URL POSTGRES_PASSWORD REDIS_PASSWORD
{{- end }}

{{/* Fail early on combinations that cannot work or are not supported. */}}
{{- define "fim-one.validate" -}}
{{- $v := .Values -}}
{{- $howto := "see deploy/helm/fim-one/README.md \"Keys\": kubectl create secret generic fim-one-keys --from-literal=JWT_SECRET_KEY=$(openssl rand -hex 32) --from-literal=CREDENTIAL_ENCRYPTION_KEY=$(openssl rand -hex 32) --from-literal=FIM_SETUP_TOKEN=$(openssl rand -hex 16), then --set secrets.existingSecret=fim-one-keys" -}}
{{- if hasKey $v "replicaCount" -}}
{{- if ne (int $v.replicaCount) 1 -}}
{{- fail "replicaCount: more than one application pod is not supported (README.md \"Replicas\"); the chart always runs one" -}}
{{- end -}}
{{- end -}}
{{- if hasKey $v "updateStrategy" -}}
{{- fail "updateStrategy is not configurable: the chart always uses Recreate so that two pods never migrate the database at once" -}}
{{- end -}}
{{- range $name := list "data" "uploads" -}}
{{- if hasKey (index $v.persistence $name) "accessModes" -}}
{{- fail (printf "persistence.%s.accessModes is not configurable: the volume is ReadWriteOnce for the single pod" $name) -}}
{{- end -}}
{{- end -}}
{{- $reserved := splitList " " (include "fim-one.reservedEnv" .) -}}
{{- range $name := keys $v.config | sortAlpha -}}
{{- if has $name $reserved -}}
{{- fail (printf "config.%s is set by the chart; see values.yaml (forwardedFor, codeExecution)" $name) -}}
{{- end -}}
{{- end -}}
{{- range $name := keys $v.secrets.env | sortAlpha -}}
{{- if has $name $reserved -}}
{{- fail (printf "secrets.env.%s is set by the chart; see values.yaml (forwardedFor, codeExecution)" $name) -}}
{{- end -}}
{{- end -}}
{{- range $e := $v.extraEnv -}}
{{- if has (toString $e.name) $reserved -}}
{{- fail (printf "extraEnv %s is set by the chart; see values.yaml (forwardedFor, codeExecution)" $e.name) -}}
{{- end -}}
{{- end -}}
{{- /* A trusted proxy range may not be wider than /8 (IPv4) or /16 (IPv6):
       anything in it can claim any client address. */ -}}
{{- range $p := $v.forwardedFor.trustedProxies -}}
{{- $entry := toString $p -}}
{{- if not (regexMatch "^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$" $entry) -}}
{{- fail (printf "forwardedFor.trustedProxies: %q is not an address or CIDR range; list the Ingress controller's pod network, or set forwardedFor.allowAny=true on purpose" $entry) -}}
{{- end -}}
{{- if contains "/" $entry -}}
{{- $bits := int (last (splitList "/" $entry)) -}}
{{- $min := ternary 16 8 (contains ":" $entry) -}}
{{- if lt $bits $min -}}
{{- fail (printf "forwardedFor.trustedProxies: %s is wider than /%d and would let a large part of the network set any client address; list the Ingress controller's pod network, or set forwardedFor.allowAny=true on purpose" $entry $min) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $v.secrets.generate -}}
{{- if and (not $v.secrets.existingSecret) (or (not $v.secrets.jwtSecretKey) (not $v.secrets.credentialEncryptionKey)) -}}
{{- fail (printf "JWT_SECRET_KEY and CREDENTIAL_ENCRYPTION_KEY are not given and are not generated by default; %s" $howto) -}}
{{- end -}}
{{- if and $v.postgresql.enabled (not $v.postgresql.auth.existingSecret) (not $v.postgresql.auth.password) -}}
{{- fail "postgresql.auth.password or postgresql.auth.existingSecret is required (e.g. --set postgresql.auth.password=$(openssl rand -hex 24))" -}}
{{- end -}}
{{- if and $v.redis.enabled (not $v.redis.auth.existingSecret) (not $v.redis.auth.password) -}}
{{- fail "redis.auth.password or redis.auth.existingSecret is required (e.g. --set redis.auth.password=$(openssl rand -hex 24))" -}}
{{- end -}}
{{- end -}}
{{- range $key := list "jwtSecretKey" "credentialEncryptionKey" -}}
{{- $val := index $v.secrets $key -}}
{{- if and $val (lt (len $val) 32) -}}
{{- fail (printf "secrets.%s must be at least 32 characters" $key) -}}
{{- end -}}
{{- end -}}
{{- range $c := list "postgresql" "redis" -}}
{{- $pw := toString (index $v $c "auth" "password") -}}
{{- if and $pw (not (regexMatch "^[A-Za-z0-9._~-]{16,}$" $pw)) -}}
{{- fail (printf "%s.auth.password: use at least 16 letters, digits or - . _ ~ (it goes into a connection URL unescaped)" $c) -}}
{{- end -}}
{{- end -}}
{{- if and (not $v.postgresql.enabled) (not $v.externalDatabase.url) (not $v.externalDatabase.existingSecret) -}}
{{- fail "postgresql.enabled is false: set externalDatabase.url or externalDatabase.existingSecret" -}}
{{- end -}}
{{- if not (has $v.codeExecution.mode (list "disabled" "local")) -}}
{{- fail "codeExecution.mode must be disabled or local (isolated code execution inside the cluster is not provided)" -}}
{{- end -}}
{{- if and (eq $v.codeExecution.mode "local") (not $v.codeExecution.acknowledgeLocal) -}}
{{- fail "codeExecution.mode=local runs user code inside the application pod, next to every user's files; read values.yaml codeExecution and set codeExecution.acknowledgeLocal=true" -}}
{{- end -}}
{{- if and (or (not $v.persistence.data.enabled) (not $v.persistence.uploads.enabled)) (not $v.persistence.acknowledgeEphemeral) -}}
{{- fail "persistence.data or persistence.uploads is disabled: uploads and the vector store would be lost whenever the pod is replaced; set persistence.acknowledgeEphemeral=true to accept that" -}}
{{- end -}}
{{- end }}
