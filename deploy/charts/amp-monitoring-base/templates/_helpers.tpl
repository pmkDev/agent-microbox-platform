{{/* Labels shared by every object of this chart. */}}
{{- define "amp-monitoring-base.labels" -}}
app.kubernetes.io/name: amp-monitoring-base
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: amp
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* A NetworkPolicy peer: pods of this namespace that match a selector. */}}
{{- define "amp-monitoring-base.peer" -}}
- podSelector: {{- toYaml . | nindent 4 }}
{{- end -}}
