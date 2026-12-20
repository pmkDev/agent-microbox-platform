{{/* Labels shared by every object of this chart. */}}
{{- define "amp-exporter.labels" -}}
app.kubernetes.io/name: amp-exporter
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* What the Service and the NetworkPolicies select the pods by. */}}
{{- define "amp-exporter.selector" -}}
app.kubernetes.io/name: amp-exporter
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* The image: AMP's own images are built and imported by ./setup, never pulled. */}}
{{- define "amp-exporter.image" -}}
{{- $tag := required "image.tag is set by ./setup (helmfile state value images.tag)" .Values.image.tag -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{/* Restricted Pod Security Standard: non-root, no privilege escalation, no capabilities. */}}
{{- define "amp-exporter.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "amp-exporter.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: ["ALL"]
{{- end -}}
