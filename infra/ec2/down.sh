#!/usr/bin/env bash
# Destroy everything up.sh created (instance, its volume, security group, key pair). Safe to re-run.
set -uo pipefail
cd "$(dirname "$0")"
STATE=.state
TAG=digital-twin-e2e
REGION=$(cat "$STATE/region" 2>/dev/null || aws configure get region || echo us-east-1)

IDS=$(aws ec2 describe-instances --region "$REGION" --filters Name=tag:Project,Values=$TAG \
      Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[].Instances[].InstanceId' --output text)
if [ -n "$IDS" ]; then
  echo "terminating: $IDS"
  aws ec2 terminate-instances --region "$REGION" --instance-ids $IDS >/dev/null
  aws ec2 wait instance-terminated --region "$REGION" --instance-ids $IDS
fi
for v in $(aws ec2 describe-volumes --region "$REGION" --filters Name=tag:Project,Values=$TAG Name=status,Values=available --query 'Volumes[].VolumeId' --output text); do
  aws ec2 delete-volume --region "$REGION" --volume-id "$v" && echo "deleted volume $v"
done
SG=$(aws ec2 describe-security-groups --region "$REGION" --filters Name=group-name,Values=$TAG --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null)
[ -n "$SG" ] && [ "$SG" != "None" ] && aws ec2 delete-security-group --region "$REGION" --group-id "$SG" && echo "deleted sg $SG"
aws ec2 delete-key-pair --region "$REGION" --key-name "$TAG" >/dev/null 2>&1 && echo "deleted key pair"
# per-instance files only; .state/live.env is the user's config and must survive teardown
rm -f .state/instance .state/ip .state/region .state/key.pem .state/known_hosts .state/kubeconfig .state/q.sh
echo "remaining tagged instances:"; aws ec2 describe-instances --region "$REGION" --filters Name=tag:Project,Values=$TAG \
  Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[].Instances[].InstanceId' --output text
