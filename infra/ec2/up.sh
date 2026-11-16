#!/usr/bin/env bash
# Launch ONE ephemeral spot EC2 instance for the k3s end-to-end test.
# Cost guard rails: single t3.large spot (~$0.03/h), 30 GB gp3, SSH only from your current IP,
# shutdown-behaviour=terminate plus a dead-man `shutdown` after $TTL_MIN minutes, everything tagged
# so down.sh can find and delete it. Never creates EKS, NAT gateways, load balancers or extra nodes.
set -euo pipefail
cd "$(dirname "$0")"
REGION=${AWS_REGION:-$(aws configure get region || echo us-east-1)}
TYPE=${INSTANCE_TYPE:-t3.large}
TTL_MIN=${TTL_MIN:-180}
TAG=digital-twin-e2e
STATE=.state; mkdir -p "$STATE"

MYIP=$(curl -fsS https://checkip.amazonaws.com | tr -d '\n')
VPC=$(aws ec2 describe-vpcs --region "$REGION" --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
AMI=$(aws ssm get-parameter --region "$REGION" --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 --query Parameter.Value --output text)

if [ ! -f "$STATE/key.pem" ]; then
  aws ec2 create-key-pair --region "$REGION" --key-name "$TAG" --key-type ed25519 \
    --tag-specifications "ResourceType=key-pair,Tags=[{Key=Project,Value=$TAG}]" \
    --query KeyMaterial --output text > "$STATE/key.pem"
  chmod 600 "$STATE/key.pem"
fi

SG=$(aws ec2 describe-security-groups --region "$REGION" --filters Name=group-name,Values=$TAG Name=vpc-id,Values=$VPC \
      --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null || true)
if [ -z "$SG" ] || [ "$SG" = "None" ]; then
  SG=$(aws ec2 create-security-group --region "$REGION" --group-name "$TAG" --description "digital-twin e2e (ssh from operator only)" \
        --vpc-id "$VPC" --tag-specifications "ResourceType=security-group,Tags=[{Key=Project,Value=$TAG}]" --query GroupId --output text)
fi
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG" --protocol tcp --port 22 --cidr "$MYIP/32" >/dev/null 2>&1 || true

USERDATA=$(printf '#!/bin/bash\nshutdown -h +%s "digital-twin e2e TTL reached"\n' "$TTL_MIN" | base64 -w0)
IID=$(aws ec2 run-instances --region "$REGION" --image-id "$AMI" --instance-type "$TYPE" --count 1 \
  --key-name "$TAG" --security-group-ids "$SG" \
  --instance-market-options 'MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate}' \
  --instance-initiated-shutdown-behavior terminate \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=30,VolumeType=gp3,DeleteOnTermination=true}' \
  --metadata-options 'HttpTokens=required,HttpPutResponseHopLimit=1' \
  --user-data "$USERDATA" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Project,Value=$TAG},{Key=Name,Value=$TAG}]" "ResourceType=volume,Tags=[{Key=Project,Value=$TAG}]" \
  --query 'Instances[0].InstanceId' --output text)
echo "$IID" > "$STATE/instance"; echo "$REGION" > "$STATE/region"
aws ec2 wait instance-running --region "$REGION" --instance-ids "$IID"
IP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$IID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "$IP" > "$STATE/ip"
echo "instance=$IID ip=$IP (auto-terminates in ${TTL_MIN}m)"
for _ in $(seq 1 40); do
  ssh -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" -o ConnectTimeout=5 \
      -i "$STATE/key.pem" "ec2-user@$IP" true 2>/dev/null && { echo "ssh ready"; exit 0; }
  sleep 5
done
echo "ssh did not come up" >&2; exit 1
