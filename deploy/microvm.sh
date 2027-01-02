# shellcheck shell=bash
# Full mode's microVM backend, for ./setup and ./teardown (docs/microvm-backend.md), and what lite
# mode's package fetch shares with it: the hand-over storage and the look at AppArmor. Sourced
# after deploy/lib.sh.
#
# - amp_microvm_kvm_group: the GID that owns /dev/kvm, for the run pods'
#   supplementalGroups (the device plugin passes the node in with the host's owner and
#   mode).
# - amp_microvm_apparmor_problem: why this host cannot start a run pod, or nothing.
# - amp_microvm_image_store, amp_microvm_fill_image_store: the image store's directory, and
#   the job that fills it (ADR-0022).
# - amp_microvm_forwarder_tls: the forwarder's TLS certificate for
#   host.microsandbox.internal (Secret amp-runs/amp-forwarder-tls, type kubernetes.io/tls)
#   and the CA microbox verifies it with (ConfigMap amp-runs/amp-forwarder-ca, key ca.pem,
#   which the run pods mount at /var/run/amp/forwarder/ca.pem, the path of microbox's
#   amp-forwarder profile). The CA's key exists only while this function runs: nothing
#   can sign another certificate the box would trust for the forwarder.

# - amp_microvm_handover: the hand-over storage's directory on this machine
#   (deploy/charts/amp-sandbox-service/templates/handover.yaml). The sandbox service writes
#   handed-over repositories there and deletes them; the run pods' group may only read,
#   but for the directory that a package fetch gets for what it downloads (ADR-0020).

AMP_HANDOVER_DIR=/var/lib/amp-handover
AMP_HANDOVER_OWNER=65532:10001
# The set-group-id bit gives everything in it the run pods' group.
AMP_HANDOVER_MODE=2750
# The image store (deploy/charts/amp-microvm/templates/image-store.yaml): the runner's UID fills
# it, and microbox refuses a directory that others can write.
AMP_IMAGE_STORE_DIR=/var/lib/amp-image-store
AMP_IMAGE_STORE_OWNER=10001:10001
AMP_IMAGE_STORE_MODE=755
AMP_FORWARDER_NAME=host.microsandbox.internal
AMP_FORWARDER_TLS_SECRET=amp-forwarder-tls
AMP_FORWARDER_CA_CONFIGMAP=amp-forwarder-ca
# Valid long enough for a local platform; ./teardown removes both with amp-runs.
AMP_FORWARDER_TLS_DAYS=3650

amp_microvm_kvm_group() {
  local gid
  gid=$(stat -c %g /dev/kvm 2>/dev/null || echo 0)
  # 0 means none: the root group is never handed to a run pod (the chart leaves
  # supplementalGroups out), so such a device must be world-writable, as on CI runners.
  printf '%s\n' "$gid"
}

# What the kubelet and containerd look at before they start a pod with an AppArmor profile.
# AMP_APPARMOR_ROOT: another root directory, for the tests.
amp_microvm_apparmor_problem() {
  local root=${AMP_APPARMOR_ROOT:-}
  if [ "$(cat "$root/sys/module/apparmor/parameters/enabled" 2>/dev/null)" != Y ]; then
    echo "AppArmor is not enabled in this kernel, and the run pods require it"
  elif [ ! -e "$root/sys/kernel/security/apparmor" ]; then
    echo "AppArmor is enabled, but securityfs is not mounted at /sys/kernel/security"
  elif [ ! -e "$root/sbin/apparmor_parser" ]; then
    echo "AppArmor is enabled, but /sbin/apparmor_parser is missing (package apparmor)"
  fi
}

amp_microvm_handover() {
  if [ "$(stat -c %u:%g:%a "$AMP_HANDOVER_DIR" 2>/dev/null)" = "$AMP_HANDOVER_OWNER:$AMP_HANDOVER_MODE" ]; then
    amp_already "the hand-over storage $AMP_HANDOVER_DIR"
    return
  fi
  amp_sudo install -d -o "${AMP_HANDOVER_OWNER%:*}" -g "${AMP_HANDOVER_OWNER#*:}" \
    -m "$AMP_HANDOVER_MODE" "$AMP_HANDOVER_DIR"
  amp_did "the hand-over storage $AMP_HANDOVER_DIR, for the sandbox service to write and the run pods to read"
}

# For ./teardown, after the cluster: the directory, with anything a run left there.
amp_microvm_handover_remove() {
  if [ -e "$AMP_HANDOVER_DIR" ]; then
    amp_sudo rm -rf "$AMP_HANDOVER_DIR"
    amp_did "$AMP_HANDOVER_DIR removed"
  else
    amp_already "not there"
  fi
}

amp_microvm_image_store() {
  if [ "$(stat -c %u:%g:%a "$AMP_IMAGE_STORE_DIR" 2>/dev/null)" = "$AMP_IMAGE_STORE_OWNER:$AMP_IMAGE_STORE_MODE" ]; then
    amp_already "the image store $AMP_IMAGE_STORE_DIR"
    return
  fi
  amp_sudo install -d -o "${AMP_IMAGE_STORE_OWNER%:*}" -g "${AMP_IMAGE_STORE_OWNER#*:}" \
    -m "$AMP_IMAGE_STORE_MODE" "$AMP_IMAGE_STORE_DIR"
  amp_did "the image store $AMP_IMAGE_STORE_DIR, for the run pods to start their boxes from"
}

# amp_microvm_fill_image_store <log>: one job from the chart's CronJob, which downloads the box
# images and toolchains that the store lacks, and deletes what no run can use any more.
amp_microvm_fill_image_store() {
  local log=$1 job=amp-image-store-setup failed=""
  amp_kubectl delete job --namespace amp-runs "$job" --ignore-not-found >/dev/null
  amp_kubectl create job --namespace amp-runs --from=cronjob/amp-image-store "$job" >/dev/null
  # Either condition ends the job; kubectl wait watches one at a time.
  # Longer than the job's own deadline, which ends it first.
  for _ in $(seq 200); do
    case "$(amp_kubectl get job --namespace amp-runs "$job" \
      --output jsonpath='{.status.conditions[?(@.status=="True")].type}')" in
    *Complete*) failed=no && break ;;
    *Failed*) failed=yes && break ;;
    esac
    sleep 10
  done
  amp_kubectl logs --namespace amp-runs "job/$job" >"$log" 2>&1 || true
  if [ "$failed" != no ]; then
    amp_die "the image store was not filled" "Look: $log" \
      "and: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl describe job --namespace amp-runs $job"
  fi
  # A second ./setup fetches and deletes nothing; a log that cannot be read does not say so.
  if grep -q ': present (' "$log" && ! grep -Eq ': new \(|^deleted ' "$log"; then
    amp_already "every box image and toolchain that a run can name, checked"
  else
    amp_did "the image store holds every box image and toolchain that a run can name"
  fi
}

# For ./teardown, after the cluster.
amp_microvm_image_store_remove() {
  if [ -e "$AMP_IMAGE_STORE_DIR" ]; then
    amp_sudo rm -rf "$AMP_IMAGE_STORE_DIR"
    amp_did "$AMP_IMAGE_STORE_DIR removed"
  else
    amp_already "not there"
  fi
}

# amp_microvm_forwarder_tls_present: both objects exist, and the certificate is for the
# forwarder's name and chains to the CA.
amp_microvm_forwarder_tls_present() {
  local scratch ok=1
  amp_kubectl get secret --namespace amp-runs "$AMP_FORWARDER_TLS_SECRET" >/dev/null 2>&1 || return 1
  amp_kubectl get configmap --namespace amp-runs "$AMP_FORWARDER_CA_CONFIGMAP" >/dev/null 2>&1 || return 1
  scratch=$(mktemp -d)
  amp_kubectl get configmap --namespace amp-runs "$AMP_FORWARDER_CA_CONFIGMAP" \
    --output jsonpath='{.data.ca\.pem}' >"$scratch/ca.pem"
  amp_kubectl get secret --namespace amp-runs "$AMP_FORWARDER_TLS_SECRET" \
    --output jsonpath='{.data.tls\.crt}' | base64 -d >"$scratch/tls.crt"
  openssl verify -CAfile "$scratch/ca.pem" -verify_hostname "$AMP_FORWARDER_NAME" \
    "$scratch/tls.crt" >/dev/null 2>&1 || ok=0
  rm -rf "$scratch"
  [ "$ok" = 1 ]
}

amp_microvm_forwarder_tls() {
  command -v openssl >/dev/null 2>&1 ||
    amp_die "full mode needs openssl to make the forwarder's TLS certificate" \
      "On Debian or Ubuntu: sudo apt-get install -y openssl"
  if amp_microvm_forwarder_tls_present; then
    amp_already "the forwarder's certificate for $AMP_FORWARDER_NAME and its CA (amp-runs)"
    return
  fi
  local scratch
  scratch=$(mktemp -d)
  chmod 0700 "$scratch"
  (
    cd "$scratch" || exit 1
    umask 077
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
      -keyout ca.key -out ca.pem -days "$AMP_FORWARDER_TLS_DAYS" \
      -subj "/CN=AMP forwarder CA" \
      -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign" 2>/dev/null
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
      -keyout tls.key -out tls.csr -subj "/CN=$AMP_FORWARDER_NAME" 2>/dev/null
    printf 'subjectAltName=DNS:%s\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n' \
      "$AMP_FORWARDER_NAME" >tls.ext
    openssl x509 -req -in tls.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
      -days "$AMP_FORWARDER_TLS_DAYS" -extfile tls.ext -out tls.crt 2>/dev/null
    # The CA's key goes now: nothing else is ever signed with it.
    rm -f ca.key ca.srl tls.csr
  )
  amp_kubectl delete secret --namespace amp-runs "$AMP_FORWARDER_TLS_SECRET" --ignore-not-found >/dev/null
  amp_kubectl delete configmap --namespace amp-runs "$AMP_FORWARDER_CA_CONFIGMAP" --ignore-not-found >/dev/null
  # From files, so the key is never on a command line.
  amp_kubectl create secret tls --namespace amp-runs "$AMP_FORWARDER_TLS_SECRET" \
    --cert "$scratch/tls.crt" --key "$scratch/tls.key" >/dev/null
  amp_kubectl label secret --namespace amp-runs "$AMP_FORWARDER_TLS_SECRET" app.kubernetes.io/part-of=amp >/dev/null
  amp_kubectl create configmap --namespace amp-runs "$AMP_FORWARDER_CA_CONFIGMAP" \
    --from-file "ca.pem=$scratch/ca.pem" >/dev/null
  rm -rf "$scratch"
  amp_kubectl label configmap --namespace amp-runs "$AMP_FORWARDER_CA_CONFIGMAP" app.kubernetes.io/part-of=amp >/dev/null
  amp_did "the forwarder's certificate for $AMP_FORWARDER_NAME (Secret amp-runs/$AMP_FORWARDER_TLS_SECRET)" \
    "and its CA (ConfigMap amp-runs/$AMP_FORWARDER_CA_CONFIGMAP); the CA's key is gone"
}

# amp_microvm_wait_for_kvm: the device plugin has registered /dev/kvm with the kubelet.
amp_microvm_wait_for_kvm() {
  local count=""
  for _ in $(seq 60); do
    count=$(amp_kubectl get nodes --output jsonpath='{.items[0].status.allocatable.devic\.es/kvm}' 2>/dev/null || true)
    [ -n "$count" ] && [ "$count" != 0 ] && break
    sleep 2
  done
  if [ -z "$count" ] || [ "$count" = 0 ]; then
    amp_die "the node offers no devic.es/kvm: the KVM device plugin did not register /dev/kvm" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace kube-system daemonset/amp-kvm-device-plugin"
  fi
  amp_ok "the node offers /dev/kvm to $count run pod(s) at once (devic.es/kvm)"
}
