{{/* Labels shared by every object of this chart. */}}
{{- define "amp-sandbox-service.labels" -}}
app.kubernetes.io/name: amp-sandbox-service
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* What the Service and the NetworkPolicies select the pods by. */}}
{{- define "amp-sandbox-service.selector" -}}
app.kubernetes.io/name: amp-sandbox-service
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* The image: AMP's own images are built and imported by ./setup, never pulled. */}}
{{- define "amp-sandbox-service.image" -}}
{{- $tag := required "image.tag is set by ./setup (helmfile state value images.tag)" .Values.image.tag -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{/* Restricted Pod Security Standard: non-root, no privilege escalation, no capabilities. */}}
{{- define "amp-sandbox-service.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "amp-sandbox-service.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: ["ALL"]
{{- end -}}

{{/* Whether the backend starts Jobs in the run namespace: the microVM backend its runs, and
both that serve real repositories the package fetch (ADR-0020). */}}
{{- define "amp-sandbox-service.startsJobs" -}}
{{- or (eq .Values.backend "microvm") (eq .Values.backend "container") -}}
{{- end }}
