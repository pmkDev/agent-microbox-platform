{{/* Labels shared by every object of this chart. */}}
{{- define "amp-key-proxy.labels" -}}
app.kubernetes.io/name: amp-key-proxy
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* What the Service and the NetworkPolicies select the pods by. */}}
{{- define "amp-key-proxy.selector" -}}
app.kubernetes.io/name: amp-key-proxy
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* The image: AMP's own images are built and imported by ./setup, never pulled. */}}
{{- define "amp-key-proxy.image" -}}
{{- $tag := required "image.tag is set by ./setup (helmfile state value images.tag)" .Values.image.tag -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{/* Restricted Pod Security Standard: non-root, no privilege escalation, no capabilities. */}}
{{- define "amp-key-proxy.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "amp-key-proxy.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: ["ALL"]
{{- end -}}
