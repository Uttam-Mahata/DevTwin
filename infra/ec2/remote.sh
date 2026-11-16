#!/usr/bin/env bash
# Runs ON the EC2 instance: install docker + single-node k3s, build & import the image, deploy the
# k3s-e2e overlay, then run the e2e driver. Expects the repo at ~/digital-twin and the Claude token at
# ~/claude_oauth_token (mode 600).
set -euo pipefail
cd ~/digital-twin

if ! command -v docker >/dev/null; then
  sudo dnf install -y -q docker git >/dev/null
  sudo systemctl enable --now docker
fi
if ! command -v k3s >/dev/null; then
  curl -sfL https://get.k3s.io | sudo INSTALL_K3S_EXEC="--disable traefik --write-kubeconfig-mode 644" sh - >/dev/null
fi
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
K="sudo k3s kubectl"

echo "== build image"
sudo docker build -q --build-arg INSTALL_AZ=0 -f deploy/docker/Dockerfile -t digital-twin:e2e . >/dev/null
sudo docker save digital-twin:e2e | sudo k3s ctr images import - >/dev/null

echo "== secrets"
$K apply -f deploy/k8s/base/namespace.yaml >/dev/null
# Reuse existing secrets on re-runs: Postgres only applies POSTGRES_PASSWORD when it first initialises
# its volume, so rotating it here would lock the app out of an existing database.
get() { $K -n digital-twin get secret "$1" -o jsonpath="{.data.$2}" 2>/dev/null | base64 -d; }
PGPW=$(get twin-postgres password); [ -n "$PGPW" ] || PGPW=$(openssl rand -hex 16)
ADMIN=$(get twin-admin token); [ -n "$ADMIN" ] || ADMIN=$(openssl rand -hex 24)
$K -n digital-twin create secret generic twin-postgres --from-literal=password="$PGPW" \
  --from-literal=url="postgresql://twin:$PGPW@twin-postgres:5432/twin?sslmode=disable" --dry-run=client -o yaml | $K apply -f - >/dev/null
$K -n digital-twin create secret generic twin-admin --from-literal=token="$ADMIN" --dry-run=client -o yaml | $K apply -f - >/dev/null
$K -n digital-twin create secret generic twin-secrets --from-file=e2e.claude_oauth_token="$HOME/claude_oauth_token" \
  --dry-run=client -o yaml | $K apply -f - >/dev/null
shred -u "$HOME/claude_oauth_token"

echo "== deploy"
$K apply -k deploy/k8s/overlays/k3s-e2e >/dev/null
# same image tag on rebuilds: force the pod to pick up the freshly imported image
$K -n digital-twin delete pod twin-orchestrator-0 --ignore-not-found --wait=true >/dev/null
$K -n digital-twin rollout status statefulset/twin-postgres --timeout=300s
$K -n digital-twin wait --for=create pod/twin-orchestrator-0 --timeout=120s >/dev/null
$K -n digital-twin wait --for=condition=Ready pod/twin-orchestrator-0 --timeout=300s

echo "== e2e"
TWIN_ADMIN_TOKEN="$ADMIN" python3 infra/ec2/e2e_driver.py
