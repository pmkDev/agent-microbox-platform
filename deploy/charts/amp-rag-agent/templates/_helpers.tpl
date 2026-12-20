{{/* Labels shared by every object of this chart. */}}
{{- define "amp-rag-agent.labels" -}}
app.kubernetes.io/name: amp-rag-agent
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* What the Service and the NetworkPolicies select the pods by. */}}
{{- define "amp-rag-agent.selector" -}}
app.kubernetes.io/name: amp-rag-agent
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* The image: AMP's own images are built and imported by ./setup, never pulled. */}}
{{- define "amp-rag-agent.image" -}}
{{- $tag := required "image.tag is set by ./setup (helmfile state value images.tag)" .Values.image.tag -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{/* Restricted Pod Security Standard: non-root, no privilege escalation, no capabilities. */}}
{{- define "amp-rag-agent.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "amp-rag-agent.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: ["ALL"]
{{- end -}}
