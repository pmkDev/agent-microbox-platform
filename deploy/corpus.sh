# shellcheck shell=bash
# The RAG agent's corpus, for ./setup. Sourced after deploy/lib.sh and deploy/scenarios.sh.
#
# By default the RAG agent answers from the invented corpus in its image (ADR-0008). With
# `./setup --corpus job-radar=<snapshot.json>` setup imports a snapshot made with
# job-radar's CLI (`job-radar snapshot`, .job-radar/snapshot.json): the importer runs in
# AMP's RAG agent image, without network, and writes the postings gzip-compressed to the
# ignored folder local/corpus/ of this checkout; setup puts that file into the ConfigMap
# amp/amp-rag-corpus, never into a Helm value, and the RAG agent ingests it into its own
# pgvector table at start. Nothing here prints a posting. Without the flag the invented
# corpus is used again, and the ConfigMap is removed.

AMP_CORPUS_DIR="$AMP_ROOT/local/corpus"
AMP_CORPUS_FILE="$AMP_CORPUS_DIR/job-radar.jsonl.gz"
AMP_CORPUS_CONFIGMAP=amp-rag-corpus
AMP_CORPUS_VALUES="$AMP_STATE_DIR/corpus-values.yaml"
# A ConfigMap holds at most 1 MiB, and binary data is stored base64-encoded (4/3).
AMP_CORPUS_MAX_BYTES=760000

# amp_corpus_configure <"" or job-radar=<path>> <image tag>: before helmfile apply. Writes
# the corpus state values and, for job-radar, the import and its ConfigMap.
amp_corpus_configure() {
  local request=$1 image_tag=$2 snapshot digest current size scratch
  mkdir -p "$AMP_STATE_DIR"
  if [ -z "$request" ]; then
    printf 'corpus:\n  name: invented\n' >"$AMP_CORPUS_VALUES"
    amp_ok "the invented corpus in the RAG agent's image"
    return
  fi
  case $request in
    job-radar=?*) snapshot=${request#job-radar=} ;;
    *) amp_die "unknown corpus '$request'" "Use --corpus job-radar=<path to job-radar's snapshot.json>." ;;
  esac
  { [ -r "$snapshot" ] && [ -f "$snapshot" ]; } ||
    amp_die "cannot read the job-radar snapshot $snapshot" \
      "Make one with job-radar's CLI (npm run snapshot there), then pass .job-radar/snapshot.json."
  amp_docker_image rag-agent "$image_tag"
  mkdir -p "$AMP_CORPUS_DIR"
  scratch=$(mktemp "$AMP_CORPUS_DIR/.import.XXXXXX")
  # No network, no mount: the snapshot goes in on stdin, the corpus comes out on stdout.
  if ! docker run --rm --interactive --network none \
    --entrypoint /opt/amp/venv/bin/amp-corpus-import-job-radar \
    "localhost/amp/rag-agent:$image_tag" - --output - <"$snapshot" >"$scratch" 2>"$AMP_STATE_DIR/corpus-import.log"; then
    rm -f "$scratch"
    amp_die "the job-radar snapshot could not be imported" "Look: $AMP_STATE_DIR/corpus-import.log"
  fi
  mv "$scratch" "$AMP_CORPUS_FILE"
  amp_info "$(sed 's/^amp-corpus-import-job-radar: //' "$AMP_STATE_DIR/corpus-import.log")"
  size=$(stat -c %s "$AMP_CORPUS_FILE")
  if [ "$size" -gt "$AMP_CORPUS_MAX_BYTES" ]; then
    amp_die "the imported corpus is $size bytes compressed; a ConfigMap holds at most $AMP_CORPUS_MAX_BYTES" \
      "Make a smaller snapshot (JOB_RADAR_SOURCES, fewer companies in job-radar), then run ./setup again."
  fi
  digest=$(sha256sum "$AMP_CORPUS_FILE" | cut -d' ' -f1)
  printf 'corpus:\n  name: job-radar\n  digest: "%s"\n' "$digest" >"$AMP_CORPUS_VALUES"
  current=$(amp_kubectl get configmap --namespace amp "$AMP_CORPUS_CONFIGMAP" \
    --output go-template='{{index .metadata.annotations "amp.pmkdev.github.io/corpus-digest"}}' 2>/dev/null || true)
  if [ "$current" = "$digest" ]; then
    amp_already "ConfigMap amp/$AMP_CORPUS_CONFIGMAP (the job-radar import, in ${AMP_CORPUS_FILE#"$AMP_ROOT"/})"
    return
  fi
  # create or replace, not apply: apply would keep a second copy in an annotation, which
  # holds at most 256 KiB.
  local verb=create
  amp_kubectl get configmap --namespace amp "$AMP_CORPUS_CONFIGMAP" >/dev/null 2>&1 && verb=replace
  amp_kubectl create configmap "$AMP_CORPUS_CONFIGMAP" --namespace amp \
    --from-file=postings.jsonl.gz="$AMP_CORPUS_FILE" --dry-run=client --output yaml |
    amp_kubectl label --local --filename - app.kubernetes.io/part-of=amp --output yaml |
    amp_kubectl annotate --local --filename - "amp.pmkdev.github.io/corpus-digest=$digest" --output yaml |
    amp_kubectl "$verb" --filename - >/dev/null
  amp_did "ConfigMap amp/$AMP_CORPUS_CONFIGMAP (the job-radar import, in ${AMP_CORPUS_FILE#"$AMP_ROOT"/})"
}

# amp_corpus_cleanup <"" or job-radar=<path>>: after helmfile apply. With the invented
# corpus, the ConfigMap of an earlier import goes; the file in local/corpus/ stays.
amp_corpus_cleanup() {
  [ -z "$1" ] || return 0
  if amp_kubectl get configmap --namespace amp "$AMP_CORPUS_CONFIGMAP" >/dev/null 2>&1; then
    amp_kubectl delete configmap --namespace amp "$AMP_CORPUS_CONFIGMAP" >/dev/null
    amp_did "the RAG agent answers from the invented corpus again (ConfigMap amp/$AMP_CORPUS_CONFIGMAP removed)"
  else
    amp_already "the RAG agent answers from the invented corpus"
  fi
}
