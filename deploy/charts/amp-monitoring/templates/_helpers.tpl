{{/* Labels shared by every object of this chart; Prometheus selects by part-of=amp. */}}
{{- define "amp-monitoring.labels" -}}
app.kubernetes.io/name: amp-monitoring
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* The image: AMP's own images are built and imported by ./setup, never pulled. */}}
{{- define "amp-monitoring.image" -}}
{{- $tag := required "image.tag is set by ./setup (helmfile state value images.tag)" .Values.image.tag -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}
