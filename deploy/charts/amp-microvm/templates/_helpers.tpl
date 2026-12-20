{{/* Labels shared by every object of this chart. */}}
{{- define "amp-microvm.labels" -}}
app.kubernetes.io/name: amp-microvm
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}
