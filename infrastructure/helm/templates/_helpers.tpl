{{/* Deterministic private proxy credential; stays in Secrets and the server proxy. */}}
{{- define "triforce.proxyMasterKey" -}}
{{- .Values.litellm.masterKey | default (printf "sk-%s" (sha256sum (printf "%s:triforce-proxy" .Values.litellm.apiKey))) -}}
{{- end -}}
