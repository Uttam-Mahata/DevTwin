#!/usr/bin/env bash
# Runs ON the EC2 instance: install docker + single-node k3s, build & import the image, deploy an
# overlay, then (MODE=e2e) run the e2e driver. Expects the repo at ~/digital-twin and secret files in
# ~/twin-secrets/ (mode 600), which are loaded into the twin-secrets Secret and then shredded.
#   MODE=e2e  (default) local channel/codehost, image without Azure CLI, runs e2e_driver.py
#   MODE=live real Google Chat + Azure DevOps (k3s-live overlay), image with Azure CLI
set -euo pipefail
cd ~/digital-twin
MODE=${MODE:-e2e}
case "$MODE" in
  e2e)  OVERLAY=k3s-e2e;  TAG=e2e;  INSTALL_AZ=0; GVISOR=${GVISOR:-0} ;;
  live) OVERLAY=k3s-live; TAG=live; INSTALL_AZ=1; GVISOR=${GVISOR:-1} ;;
  *) echo "unknown MODE=$MODE" >&2; exit 2 ;;
esac

if ! command -v docker >/dev/null; then
  sudo dnf install -y -q docker git >/dev/null
  sudo systemctl enable --now docker
fi
if ! command -v k3s >/dev/null; then
  curl -sfL https://get.k3s.io | sudo INSTALL_K3S_EXEC="--disable traefik --write-kubeconfig-mode 644" sh - >/dev/null
fi
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
K="sudo k3s kubectl"

if [ "$GVISOR" = 1 ]; then
  echo "== gVisor"
  if ! command -v runsc >/dev/null; then
    # gVisor now ships one tarball per release (runsc, containerd-shim-runsc-v1, gvisor-bin/ helpers).
    GVISOR_VERSION=${GVISOR_VERSION:-20261109.0}
    URL=https://storage.googleapis.com/gvisor/releases/release/$GVISOR_VERSION/$(uname -m)
    sudo dnf install -y -q bzip2 >/dev/null
    (cd /tmp && curl -fsSL -O "$URL/gvisor.tar.bz2" -O "$URL/gvisor.tar.bz2.sha512" \
      && sha512sum -c gvisor.tar.bz2.sha512 >/dev/null \
      && sudo tar -C /usr/local/bin -xjf gvisor.tar.bz2 \
      && sudo chmod 0755 /usr/local/bin/runsc /usr/local/bin/containerd-shim-runsc-v1)
  fi
  CFG=/var/lib/rancher/k3s/agent/etc/containerd
  for _ in $(seq 1 60); do [ -f $CFG/config.toml ] && break; sleep 2; done
  if ! sudo grep -q 'runtimes.runsc\]' $CFG/config.toml; then
    if sudo grep -q '^version = 3' $CFG/config.toml; then
      TMPL=$CFG/config-v3.toml.tmpl; PLUGIN="plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc"
    else
      TMPL=$CFG/config.toml.tmpl; PLUGIN='plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc'
    fi
    printf '{{ template "base" . }}\n\n[%s]\n  runtime_type = "io.containerd.runsc.v1"\n' "$PLUGIN" | sudo tee "$TMPL" >/dev/null
    sudo systemctl restart k3s
    for _ in $(seq 1 60); do $K get nodes 2>/dev/null | grep -q ' Ready' && break; sleep 3; done
  fi
  runsc --version | sed -n 1p   # sed reads all input: no SIGPIPE under pipefail
  # smoke test: a throwaway pod under runsc must report gVisor's kernel
  $K apply -f deploy/k8s/components/gvisor-sandbox/runtimeclass.yaml >/dev/null
  $K delete pod gvisor-smoke --ignore-not-found --wait=true >/dev/null 2>&1
  $K run gvisor-smoke --restart=Never --image=busybox:1.36 --overrides='{"spec":{"runtimeClassName":"gvisor"}}' \
     --command -- sh -c 'dmesg | head -2' >/dev/null
  $K wait --for=jsonpath='{.status.phase}'=Succeeded pod/gvisor-smoke --timeout=180s >/dev/null \
    && echo "gvisor-smoke: $($K logs gvisor-smoke | sed -n 1p)" || { echo "gVisor smoke test FAILED" >&2; $K describe pod gvisor-smoke | tail -15 >&2; exit 1; }
  $K delete pod gvisor-smoke --wait=false >/dev/null
fi

echo "== build image ($MODE)"
sudo docker build -q --build-arg INSTALL_AZ=$INSTALL_AZ -f deploy/docker/Dockerfile -t digital-twin:$TAG . >/dev/null
sudo docker save digital-twin:$TAG | sudo k3s ctr images import - >/dev/null

echo "== secrets"
$K apply -f deploy/k8s/base/namespace.yaml >/dev/null
# Reuse existing secrets on re-runs: Postgres only applies POSTGRES_PASSWORD when it first initialises
# its volume, so rotating it here would lock the app out of an existing database.
get() { $K -n digital-twin get secret "$1" -o jsonpath="{.data.$2}" 2>/dev/null | base64 -d || true; }
PGPW=$(get twin-postgres password); [ -n "$PGPW" ] || PGPW=$(openssl rand -hex 16)
ADMIN=$(get twin-admin token); [ -n "$ADMIN" ] || ADMIN=$(openssl rand -hex 24)
$K -n digital-twin create secret generic twin-postgres --from-literal=password="$PGPW" \
  --from-literal=url="postgresql://twin:$PGPW@twin-postgres:5432/twin?sslmode=disable" --dry-run=client -o yaml | $K apply -f - >/dev/null
$K -n digital-twin create secret generic twin-admin --from-literal=token="$ADMIN" --dry-run=client -o yaml | $K apply -f - >/dev/null
if [ -d "$HOME/twin-secrets" ]; then
  args=(); for f in "$HOME"/twin-secrets/*; do args+=(--from-file="$(basename "$f")=$f"); done
  $K -n digital-twin create secret generic twin-secrets "${args[@]}" --dry-run=client -o yaml | $K apply -f - >/dev/null
  shred -u "$HOME"/twin-secrets/* && rmdir "$HOME/twin-secrets"
fi

echo "== deploy ($OVERLAY)"
$K apply -k deploy/k8s/overlays/$OVERLAY >/dev/null
# same image tag on rebuilds: force the pod to pick up the freshly imported image
$K -n digital-twin delete pod twin-orchestrator-0 --ignore-not-found --wait=true >/dev/null
$K -n digital-twin rollout status statefulset/twin-postgres --timeout=300s
$K -n digital-twin wait --for=create pod/twin-orchestrator-0 --timeout=120s >/dev/null
$K -n digital-twin wait --for=condition=Ready pod/twin-orchestrator-0 --timeout=600s
rm -f deploy/k8s/overlays/k3s-live/twins.yaml   # rendered live config now lives only in the ConfigMap

if [ "$MODE" = e2e ]; then
  echo "== e2e"
  TWIN_ADMIN_TOKEN="$ADMIN" python3 infra/ec2/e2e_driver.py
else
  echo "== live twin is running"
fi
