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
A generated value that survives upgrades: the value already stored under
<key> in the chart's Secret when the release exists, else a new random one.
Call with (dict "ctx" $ "key" "NAME" "length" 32 "hex" true).
*/}}
{{- define "fim-one.keptSecret" -}}
{{- $existing := lookup "v1" "Secret" .ctx.Release.Namespace (include "fim-one.secretName" .ctx) -}}
{{- if and $existing $existing.data (hasKey $existing.data .key) -}}
{{- index $existing.data .key | b64dec -}}
{{- else if .hex -}}
{{- randAlphaNum 64 | sha256sum -}}
{{- else -}}
{{- randAlphaNum .length -}}
{{- end -}}
{{- end }}

{{/* Where the PostgreSQL password comes from: (secret name, key). */}}
{{- define "fim-one.postgresql.passwordSecret" -}}
{{- if .Values.postgresql.auth.existingSecret -}}
{{ .Values.postgresql.auth.existingSecret }}
{{- else -}}
{{ include "fim-one.secretName" . }}
{{- end -}}
{{- end }}

{{- define "fim-one.postgresql.passwordKey" -}}
{{- if .Values.postgresql.auth.existingSecret -}}
{{ .Values.postgresql.auth.secretKey }}
{{- else -}}
POSTGRES_PASSWORD
{{- end -}}
{{- end }}

{{/* Fail early on combinations that cannot work. */}}
{{- define "fim-one.validate" -}}
{{- if and (not .Values.postgresql.enabled) (not .Values.externalDatabase.url) (not .Values.externalDatabase.existingSecret) -}}
{{- fail "postgresql.enabled is false: set externalDatabase.url or externalDatabase.existingSecret" -}}
{{- end -}}
{{- if not (has .Values.codeExecution.mode (list "disabled" "local" "proxy")) -}}
{{- fail "codeExecution.mode must be disabled, local or proxy" -}}
{{- end -}}
{{- if and (eq .Values.codeExecution.mode "proxy") (not (hasPrefix "tcp://" .Values.codeExecution.proxy.endpoint)) -}}
{{- fail "codeExecution.mode=proxy needs codeExecution.proxy.endpoint (tcp://host:port)" -}}
{{- end -}}
{{- if and (eq .Values.codeExecution.mode "proxy") (not .Values.codeExecution.proxy.tokenSecret) -}}
{{- fail "codeExecution.mode=proxy needs codeExecution.proxy.tokenSecret" -}}
{{- end -}}
{{- if and (gt (int .Values.replicaCount) 1) (has "ReadWriteOnce" .Values.persistence.data.accessModes) .Values.persistence.data.enabled (not .Values.persistence.data.existingClaim) -}}
{{- fail "replicaCount > 1 needs persistence.data.accessModes [ReadWriteMany] (all pods share /app/data)" -}}
{{- end -}}
{{- if and (gt (int .Values.replicaCount) 1) (has "ReadWriteOnce" .Values.persistence.uploads.accessModes) .Values.persistence.uploads.enabled (not .Values.persistence.uploads.existingClaim) -}}
{{- fail "replicaCount > 1 needs persistence.uploads.accessModes [ReadWriteMany] (all pods share /app/uploads)" -}}
{{- end -}}
{{- if and (gt (int .Values.replicaCount) 1) (not .Values.redis.enabled) (not .Values.externalRedis.url) (not .Values.externalRedis.existingSecret) -}}
{{- fail "replicaCount > 1 needs Redis (redis.enabled or externalRedis): stop / inject messages are relayed through it" -}}
{{- end -}}
{{- end }}
