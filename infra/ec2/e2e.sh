#!/usr/bin/env bash
# One-shot: ./up.sh && ./e2e.sh ; ./down.sh   (down.sh always, even on failure)
# Ships the repo + your Claude token (from $CLAUDE_TOKEN_FILE) to the instance and runs remote.sh.
set -euo pipefail
cd "$(dirname "$0")"
STATE=.state
IP=$(cat "$STATE/ip")
TOKEN_FILE=${CLAUDE_TOKEN_FILE:-$HOME/.config/digital-twin/claude_oauth_token}
SSH=(ssh -o UserKnownHostsFile="$STATE/known_hosts" -i "$STATE/key.pem" "ec2-user@$IP")

tar -C ../.. --exclude=.venv --exclude=node_modules --exclude=.git --exclude=infra/ec2/.state \
    --exclude=__pycache__ -czf - . | "${SSH[@]}" 'rm -rf ~/digital-twin && mkdir ~/digital-twin && tar -C ~/digital-twin -xzf -'
"${SSH[@]}" 'umask 077; cat > ~/claude_oauth_token' < "$TOKEN_FILE"
"${SSH[@]}" 'bash ~/digital-twin/infra/ec2/remote.sh'
