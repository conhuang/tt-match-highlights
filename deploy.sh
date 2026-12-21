#!/usr/bin/env bash
set -euo pipefail

# Configuration with environment defaults
AWS_REGION="${AWS_REGION:-us-east-2}"
EC2_INSTANCE_ID="${EC2_INSTANCE_ID:-i-0ddbb277eaf3c1889}"
ECR_REGISTRY="${ECR_REGISTRY:-475632990529.dkr.ecr.us-east-2.amazonaws.com}"
ECR_REPOSITORY="${ECR_REPOSITORY:-tt_video_editor}"
GIT_SHA="${GIT_COMMIT_SHA:-${GITHUB_SHA:-latest}}"
S3_BUCKET_NAME="${S3_BUCKET_NAME:-tt-video-editor-storage}"
DYNAMODB_TABLE_NAME="${DYNAMODB_TABLE_NAME:-tt_video_editor_matches}"
ALLOWED_BETA_EMAILS="${ALLOWED_BETA_EMAILS:-}"
GOOGLE_CLIENT_ID="${GOOGLE_CLIENT_ID:-}"
GOOGLE_CLIENT_SECRET_SSM_PARAM="${GOOGLE_CLIENT_SECRET_SSM_PARAM:-}"

echo "🚀 Starting remote deployment to EC2 instance: $EC2_INSTANCE_ID ($AWS_REGION)..."

SSM_PARAMETERS=$(
  AWS_REGION="$AWS_REGION" \
  ECR_REGISTRY="$ECR_REGISTRY" \
  ECR_REPOSITORY="$ECR_REPOSITORY" \
  S3_BUCKET_NAME="$S3_BUCKET_NAME" \
  DYNAMODB_TABLE_NAME="$DYNAMODB_TABLE_NAME" \
  ALLOWED_BETA_EMAILS="$ALLOWED_BETA_EMAILS" \
  GOOGLE_CLIENT_ID="$GOOGLE_CLIENT_ID" \
  GOOGLE_CLIENT_SECRET_SSM_PARAM="$GOOGLE_CLIENT_SECRET_SSM_PARAM" \
  GIT_SHA="$GIT_SHA" \
  python3 - <<'PYEOF'
import json
import os
import shlex

region = os.environ["AWS_REGION"]
registry = os.environ["ECR_REGISTRY"]
repo = os.environ["ECR_REPOSITORY"]
s3_bucket = os.environ["S3_BUCKET_NAME"]
ddb_table = os.environ["DYNAMODB_TABLE_NAME"]
allowed_emails = os.environ.get("ALLOWED_BETA_EMAILS", "")
google_client_id = os.environ.get("GOOGLE_CLIENT_ID", "")
secret_ssm_param = os.environ.get("GOOGLE_CLIENT_SECRET_SSM_PARAM", "")
git_sha = os.environ["GIT_SHA"]

commands = [
    f"aws ecr get-login-password --region {shlex.quote(region)} | docker login --username AWS --password-stdin {shlex.quote(registry)}",
    f"docker pull {shlex.quote(f'{registry}/{repo}:latest')}",
    (
        'GOOGLE_CLIENT_SECRET_VAL=""; '
        f'if [ -n {shlex.quote(secret_ssm_param)} ]; then '
        f'GOOGLE_CLIENT_SECRET_VAL=$(aws ssm get-parameter --name {shlex.quote(secret_ssm_param)} --with-decryption --region {shlex.quote(region)} --query Parameter.Value --output text 2>/dev/null || true); '
        'fi'
    ),
    "docker stop tt_app || true",
    "docker rm tt_app || true",
    (
        "docker run -d --name tt_app --restart always -p 8000:80 "
        "-e STORAGE_TYPE=s3 "
        f"-e S3_BUCKET_NAME={shlex.quote(s3_bucket)} "
        "-e DB_TYPE=dynamodb -e DATABASE_TYPE=dynamodb "
        f"-e DYNAMODB_TABLE_NAME={shlex.quote(ddb_table)} "
        f"-e ALLOWED_BETA_EMAILS={shlex.quote(allowed_emails)} "
        f"-e GOOGLE_CLIENT_ID={shlex.quote(google_client_id)} "
        '-e GOOGLE_CLIENT_SECRET="$GOOGLE_CLIENT_SECRET_VAL" '
        f"-e AWS_REGION={shlex.quote(region)} "
        f"-e GIT_COMMIT_SHA={shlex.quote(git_sha)} "
        f"{shlex.quote(f'{registry}/{repo}:latest')}"
    ),
    "docker image prune -f",
]
print(json.dumps({"commands": commands}))
PYEOF
)

COMMAND_ID=$(aws ssm send-command \
  --instance-ids "$EC2_INSTANCE_ID" \
  --document-name "AWS-RunShellScript" \
  --parameters "$SSM_PARAMETERS" \
  --region "$AWS_REGION" \
  --query "Command.CommandId" --output text)

echo "📌 Submitted SSM Command ID: $COMMAND_ID"
echo "⏳ Waiting for remote execution on EC2..."

STATUS="Pending"
for i in {1..60}; do
  STATUS=$(aws ssm get-command-invocation \
    --command-id "$COMMAND_ID" \
    --instance-id "$EC2_INSTANCE_ID" \
    --region "$AWS_REGION" \
    --query "Status" --output text 2>/dev/null || echo "Pending")

  if [ "$STATUS" = "Success" ]; then
    break
  elif [ "$STATUS" = "Failed" ] || [ "$STATUS" = "Cancelled" ] || [ "$STATUS" = "TimedOut" ]; then
    break
  fi
  echo "Current status: $STATUS (waiting 10s... attempt $i/60)"
  sleep 10
done

if [ "$STATUS" != "Success" ]; then
  echo "❌ Deployment command failed on EC2 with status: $STATUS"
  aws ssm get-command-invocation \
    --command-id "$COMMAND_ID" \
    --instance-id "$EC2_INSTANCE_ID" \
    --region "$AWS_REGION" \
    --query "StandardErrorContent" --output text
  exit 1
fi

echo "✅ Deployment completed successfully on EC2!"
