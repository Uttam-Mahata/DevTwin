#!/usr/bin/env bash
# Ship the repo + secrets to the instance created by up.sh and run remote.sh.
#   ./up.sh && ./e2e.sh ; ./down.sh                      (offline-provider e2e, MODE=e2e)
#   MODE=live ./e2e.sh   (real Google Chat + Azure DevOps; reads .state/live.env or $LIVE_ENV, absolute path)
# MODE=live renders deploy/k8s/overlays/k3s-live/twins.yaml.tmpl from $LIVE_ENV (see live.env.example).
set -euo pipefail
cd "$(dirname "$0")"
STATE=.state
IP=$(cat "$STATE/ip")
MODE=${MODE:-e2e}
SECRETS=${SECRETS_DIR:-$HOME/.config/digital-twin}
SSH=(ssh -o LogLevel=ERROR -o UserKnownHostsFile="$STATE/known_hosts" -i "$STATE/key.pem" "ec2-user@$IP")

if [ "$MODE" = live ]; then
  LIVE_ENV=${LIVE_ENV:-$PWD/.state/live.env}
  set -a; source "$LIVE_ENV"; set +a
  envsubst < ../../deploy/k8s/overlays/k3s-live/twins.yaml.tmpl > ../../deploy/k8s/overlays/k3s-live/twins.yaml
  FILES=(claude_oauth_token gws_credentials.json azdo_pat)
else
  FILES=(claude_oauth_token)
fi
for f in "${FILES[@]}"; do [ -s "$SECRETS/$f" ] || { echo "missing $SECRETS/$f" >&2; exit 1; }; done

tar -C ../.. --exclude=.venv --exclude=node_modules --exclude=.git --exclude=infra/ec2/.state \
    --exclude=__pycache__ -czf - . | "${SSH[@]}" 'rm -rf ~/digital-twin && mkdir ~/digital-twin && tar -C ~/digital-twin -xzf -'
rm -f ../../deploy/k8s/overlays/k3s-live/twins.yaml
# secrets travel over ssh into a 0700 dir; remote.sh loads them into a k8s Secret then shreds them
tar -C "$SECRETS" -czf - "${FILES[@]}" | "${SSH[@]}" \
  "rm -rf ~/twin-secrets; umask 077; mkdir -p ~/twin-secrets && tar -C ~/twin-secrets -xzf - && cd ~/twin-secrets && for f in *; do [ \"$MODE\" = live ] && mv \"\$f\" \"live.\$f\" || mv \"\$f\" \"e2e.\$f\"; done"
"${SSH[@]}" "MODE=$MODE bash ~/digital-twin/infra/ec2/remote.sh"
