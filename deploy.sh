#!/usr/bin/env bash
set -euo pipefail

# Configuration with environment defaults
AWS_REGION="${AWS_REGION:-us-east-2}"
EC2_INSTANCE_ID="${EC2_INSTANCE_ID:-i-0ddbb277eaf3c1889}"
ECR_REGISTRY="${ECR_REGISTRY:-475632990529.dkr.ecr.us-east-2.amazonaws.com}"
ECR_REPOSITORY="${ECR_REPOSITORY:-tt_video_editor}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
GIT_SHA="${GIT_COMMIT_SHA:-${GITHUB_SHA:-$IMAGE_TAG}}"
S3_BUCKET_NAME="${S3_BUCKET_NAME:-tt-video-editor-storage}"
DYNAMODB_TABLE_NAME="${DYNAMODB_TABLE_NAME:-tt_video_editor_matches}"
ALLOWED_BETA_EMAILS="${ALLOWED_BETA_EMAILS:-}"
GOOGLE_CLIENT_ID="${GOOGLE_CLIENT_ID:-}"
GOOGLE_CLIENT_SECRET_SSM_PARAM="${GOOGLE_CLIENT_SECRET_SSM_PARAM:-}"
DRY_RUN="${DRY_RUN:-false}"

IMAGE="${ECR_REGISTRY}/${ECR_REPOSITORY}:${IMAGE_TAG}"

# Reject embedded newlines because values are written line-by-line to Docker --env-file
assert_no_newline() {
  local name="$1"
  local value="$2"
  if [[ "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
    echo "ERROR: $name must not contain newline characters." >&2
    exit 1
  fi
}

assert_no_newline "AWS_REGION" "$AWS_REGION"
assert_no_newline "ECR_REGISTRY" "$ECR_REGISTRY"
assert_no_newline "ECR_REPOSITORY" "$ECR_REPOSITORY"
assert_no_newline "IMAGE_TAG" "$IMAGE_TAG"
assert_no_newline "GIT_SHA" "$GIT_SHA"
assert_no_newline "S3_BUCKET_NAME" "$S3_BUCKET_NAME"
assert_no_newline "DYNAMODB_TABLE_NAME" "$DYNAMODB_TABLE_NAME"
assert_no_newline "ALLOWED_BETA_EMAILS" "$ALLOWED_BETA_EMAILS"
assert_no_newline "GOOGLE_CLIENT_ID" "$GOOGLE_CLIENT_ID"
assert_no_newline "GOOGLE_CLIENT_SECRET_SSM_PARAM" "$GOOGLE_CLIENT_SECRET_SSM_PARAM"

build_remote_script() {
  # Shell-escape every injected variable so special characters cannot break remote execution.
  {
    printf '#!/usr/bin/env bash\n'
    printf 'set -euo pipefail\n\n'
    printf 'AWS_REGION=%q\n' "$AWS_REGION"
    printf 'ECR_REGISTRY=%q\n' "$ECR_REGISTRY"
    printf 'IMAGE=%q\n' "$IMAGE"
    printf 'GIT_SHA=%q\n' "$GIT_SHA"
    printf 'S3_BUCKET_NAME=%q\n' "$S3_BUCKET_NAME"
    printf 'DYNAMODB_TABLE_NAME=%q\n' "$DYNAMODB_TABLE_NAME"
    printf 'ALLOWED_BETA_EMAILS=%q\n' "$ALLOWED_BETA_EMAILS"
    printf 'GOOGLE_CLIENT_ID=%q\n' "$GOOGLE_CLIENT_ID"
    printf 'GOOGLE_CLIENT_SECRET_SSM_PARAM=%q\n' "$GOOGLE_CLIENT_SECRET_SSM_PARAM"
    cat <<'EOF'

UPSTREAM_CONF="/etc/nginx/conf.d/tt_upstream.inc"
NGINX_SITE_CONF="/etc/nginx/conf.d/tt_video_editor.conf"
ENV_FILE="$(mktemp /tmp/tt_env.XXXXXX)"
UPSTREAM_BAK=""
SITE_BAK="${NGINX_SITE_CONF}.bak"
TMP_SITE=""
TMP_UPSTREAM=""

cleanup_temp() {
  rm -f "$ENV_FILE" "$UPSTREAM_BAK" "$TMP_SITE" "$TMP_UPSTREAM"
}
trap cleanup_temp EXIT

GOOGLE_CLIENT_SECRET_VAL=""
if [ -n "$GOOGLE_CLIENT_SECRET_SSM_PARAM" ]; then
  GOOGLE_CLIENT_SECRET_VAL="$(aws ssm get-parameter \
    --name "$GOOGLE_CLIENT_SECRET_SSM_PARAM" \
    --with-decryption \
    --region "$AWS_REGION" \
    --query Parameter.Value \
    --output text 2>/dev/null || true)"
  GOOGLE_CLIENT_SECRET_VAL="$(printf '%s' "$GOOGLE_CLIENT_SECRET_VAL" | tr -d '\r\n')"
fi

chmod 600 "$ENV_FILE"
{
  printf 'STORAGE_TYPE=s3\n'
  printf 'S3_BUCKET_NAME=%s\n' "$S3_BUCKET_NAME"
  printf 'DB_TYPE=dynamodb\n'
  printf 'DATABASE_TYPE=dynamodb\n'
  printf 'DYNAMODB_TABLE_NAME=%s\n' "$DYNAMODB_TABLE_NAME"
  printf 'ALLOWED_BETA_EMAILS=%s\n' "$ALLOWED_BETA_EMAILS"
  printf 'GOOGLE_CLIENT_ID=%s\n' "$GOOGLE_CLIENT_ID"
  printf 'GOOGLE_CLIENT_SECRET=%s\n' "$GOOGLE_CLIENT_SECRET_VAL"
  printf 'AWS_REGION=%s\n' "$AWS_REGION"
  printf 'GIT_COMMIT_SHA=%s\n' "$GIT_SHA"
} > "$ENV_FILE"

echo "[1/8] Logging in to ECR and pulling $IMAGE..."
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$ECR_REGISTRY"
docker pull "$IMAGE"

echo "[2/8] Detecting active API slot..."
BLUE_RUNNING="$(docker inspect -f '{{.State.Running}}' tt_api_blue 2>/dev/null || echo "false")"
GREEN_RUNNING="$(docker inspect -f '{{.State.Running}}' tt_api_green 2>/dev/null || echo "false")"
if [ "$BLUE_RUNNING" = "true" ] && [ "$GREEN_RUNNING" != "true" ]; then
  OLD_API="tt_api_blue"
  CANDIDATE="tt_api_green"
  NEW_PORT="8002"
elif [ "$GREEN_RUNNING" = "true" ] && [ "$BLUE_RUNNING" != "true" ]; then
  OLD_API="tt_api_green"
  CANDIDATE="tt_api_blue"
  NEW_PORT="8001"
elif [ "$BLUE_RUNNING" = "true" ] && [ "$GREEN_RUNNING" = "true" ]; then
  if [ -f "$UPSTREAM_CONF" ] && grep -q '127\.0\.0\.1:8002' "$UPSTREAM_CONF"; then
    OLD_API="tt_api_green"
    CANDIDATE="tt_api_blue"
    NEW_PORT="8001"
  else
    OLD_API="tt_api_blue"
    CANDIDATE="tt_api_green"
    NEW_PORT="8002"
  fi
else
  OLD_API=""
  CANDIDATE="tt_api_blue"
  NEW_PORT="8001"
fi
echo "Selected candidate=$CANDIDATE (port $NEW_PORT), previous=${OLD_API:-none}"

echo "[3/8] Cleaning up any stale candidate container: $CANDIDATE"
docker rm -f "$CANDIDATE" 2>/dev/null || true

echo "[4/8] Starting candidate API container $CANDIDATE on 127.0.0.1:${NEW_PORT}:80..."
docker run -d \
  --name "$CANDIDATE" \
  --restart always \
  -p "127.0.0.1:${NEW_PORT}:80" \
  --env-file "$ENV_FILE" \
  "$IMAGE" >/dev/null

echo "[5/8] Waiting for health check at http://127.0.0.1:${NEW_PORT}/api/health..."
HEALTH_OK="false"
HEALTH_JSON=""
for attempt in $(seq 1 30); do
  if HEALTH_JSON="$(curl -sf --max-time 5 "http://127.0.0.1:${NEW_PORT}/api/health")"; then
    HEALTH_OK="true"
    echo "Health check succeeded on attempt ${attempt}/30."
    break
  fi
  echo "Health check not ready yet (attempt ${attempt}/30)..."
  sleep 2
done

if [ "$HEALTH_OK" != "true" ]; then
  echo "ERROR: Candidate $CANDIDATE failed health check! Recent logs:" >&2
  docker logs --tail 50 "$CANDIDATE" >&2 || true
  docker rm -f "$CANDIDATE" 2>/dev/null || true
  exit 1
fi

echo "[6/8] Updating Nginx upstream config atomically, validating, and reloading..."
UPSTREAM_HAD_PREV="false"
if [ -f "$UPSTREAM_CONF" ]; then
  UPSTREAM_HAD_PREV="true"
  UPSTREAM_BAK="$(mktemp /tmp/tt_upstream.bak.XXXXXX)"
  cp -a "$UPSTREAM_CONF" "$UPSTREAM_BAK"
fi

SITE_MIGRATED="false"
if [ -f "$NGINX_SITE_CONF" ]; then
  NEED_PROXY_MIGRATE="false"
  NEED_INCLUDE_MIGRATE="false"
  if grep -qE 'proxy_pass[[:space:]]+http://127\.0\.0\.1:8000/?;' "$NGINX_SITE_CONF"; then
    NEED_PROXY_MIGRATE="true"
  fi
  if ! grep -rqE 'tt_upstream\.inc|upstream[[:space:]]+tt_api_backend' /etc/nginx/nginx.conf /etc/nginx/conf.d/*.conf 2>/dev/null; then
    NEED_INCLUDE_MIGRATE="true"
  fi
  if [ "$NEED_PROXY_MIGRATE" = "true" ] || [ "$NEED_INCLUDE_MIGRATE" = "true" ]; then
    echo "Migrating $NGINX_SITE_CONF to use tt_api_backend upstream (backup: $SITE_BAK)..."
    cp -a "$NGINX_SITE_CONF" "$SITE_BAK"
    TMP_SITE="$(mktemp "${NGINX_SITE_CONF}.tmp.XXXXXX")"
    {
      if [ "$NEED_INCLUDE_MIGRATE" = "true" ]; then
        printf 'include %s;\n\n' "$UPSTREAM_CONF"
      fi
      if [ "$NEED_PROXY_MIGRATE" = "true" ]; then
        sed -E 's|(proxy_pass[[:space:]]+)http://127\.0\.0\.1:8000/?;|\1http://tt_api_backend;|g' "$NGINX_SITE_CONF"
      else
        cat "$NGINX_SITE_CONF"
      fi
    } > "$TMP_SITE"
    chmod 644 "$TMP_SITE"
    mv -f "$TMP_SITE" "$NGINX_SITE_CONF"
    TMP_SITE=""
    SITE_MIGRATED="true"
  fi
fi

TMP_UPSTREAM="$(mktemp "${UPSTREAM_CONF}.tmp.XXXXXX")"
printf 'upstream tt_api_backend {\n    server 127.0.0.1:%s;\n}\n' "$NEW_PORT" > "$TMP_UPSTREAM"
chmod 644 "$TMP_UPSTREAM"
mv -f "$TMP_UPSTREAM" "$UPSTREAM_CONF"
TMP_UPSTREAM=""

RELOADED_ONCE="false"
rollback_nginx() {
  echo "ERROR: Nginx validation/reload/smoke-check failed; restoring previous config and removing $CANDIDATE..." >&2
  if [ "$UPSTREAM_HAD_PREV" = "true" ] && [ -n "$UPSTREAM_BAK" ] && [ -f "$UPSTREAM_BAK" ]; then
    mv -f "$UPSTREAM_BAK" "$UPSTREAM_CONF"
    UPSTREAM_BAK=""
  else
    rm -f "$UPSTREAM_CONF"
  fi
  if [ "$SITE_MIGRATED" = "true" ] && [ -f "$SITE_BAK" ]; then
    cp -a "$SITE_BAK" "$NGINX_SITE_CONF"
  fi
  if [ "$RELOADED_ONCE" = "true" ]; then
    nginx -t && nginx -s reload || true
  fi
  docker rm -f "$CANDIDATE" 2>/dev/null || true
}

if ! nginx -t; then
  rollback_nginx
  exit 1
fi

NGINX_DUMP="$(nginx -T 2>/dev/null)" || {
  echo "ERROR: Failed to dump active Nginx configuration via nginx -T." >&2
  rollback_nginx
  exit 1
}
if ! grep -qE '^[[:space:]]*proxy_pass[[:space:]]+http://tt_api_backend/?;' <<< "$NGINX_DUMP"; then
  echo "ERROR: Active Nginx configuration (nginx -T) does not contain 'proxy_pass http://tt_api_backend'!" >&2
  rollback_nginx
  exit 1
fi

if ! nginx -s reload; then
  rollback_nginx
  exit 1
fi
RELOADED_ONCE="true"

NGINX_SMOKE_OK="false"
for smoke_attempt in $(seq 1 5); do
  if curl -sf --max-time 5 "http://127.0.0.1/api/health" >/dev/null; then
    NGINX_SMOKE_OK="true"
    echo "Nginx smoke check succeeded at http://127.0.0.1/api/health (attempt ${smoke_attempt}/5)."
    break
  fi
  sleep 1
done
if [ "$NGINX_SMOKE_OK" != "true" ]; then
  echo "ERROR: Smoke check http://127.0.0.1/api/health failed after Nginx reload!" >&2
  rollback_nginx
  exit 1
fi

if [ -n "$UPSTREAM_BAK" ]; then
  rm -f "$UPSTREAM_BAK"
  UPSTREAM_BAK=""
fi

echo "[7/8] Stopping previous API container(s)..."
if [ -n "$OLD_API" ] && docker ps -a --format '{{.Names}}' | grep -qx "$OLD_API"; then
  docker stop -t 30 "$OLD_API" || true
  docker rm "$OLD_API" || true
fi
if docker ps -a --format '{{.Names}}' | grep -qx "tt_app"; then
  echo "Stopping and removing legacy tt_app container..."
  docker stop -t 30 tt_app || true
  docker rm tt_app || true
fi

echo "[8/8] Pruning dangling Docker images..."
docker image prune -f
echo "Deployment complete: active_api=$CANDIDATE (127.0.0.1:${NEW_PORT}), image=$IMAGE"
EOF
  }
}

REMOTE_SCRIPT="$(build_remote_script)"

if [ "$DRY_RUN" = "true" ] || [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN enabled; printing generated remote deployment script without calling AWS SSM." >&2
  printf '%s\n' "$REMOTE_SCRIPT"
  exit 0
fi

echo "Starting remote deployment to EC2 instance: $EC2_INSTANCE_ID ($AWS_REGION)..."
echo "  Image: $IMAGE"

REMOTE_B64="$(printf '%s' "$REMOTE_SCRIPT" | base64 | tr -d '\n')"
REMOTE_CMD="printf '%s' '${REMOTE_B64}' | base64 -d | bash"
SSM_PARAMETERS="$(python3 -c 'import json, sys; print(json.dumps({"commands": [sys.argv[1]]}))' "$REMOTE_CMD")"

COMMAND_ID="$(aws ssm send-command \
  --instance-ids "$EC2_INSTANCE_ID" \
  --document-name "AWS-RunShellScript" \
  --parameters "$SSM_PARAMETERS" \
  --region "$AWS_REGION" \
  --query "Command.CommandId" --output text)"

echo "Submitted SSM Command ID: $COMMAND_ID"
echo "Waiting for remote execution on EC2..."

STATUS="Pending"
for i in $(seq 1 60); do
  STATUS="$(aws ssm get-command-invocation \
    --command-id "$COMMAND_ID" \
    --instance-id "$EC2_INSTANCE_ID" \
    --region "$AWS_REGION" \
    --query "Status" --output text 2>/dev/null || echo "Pending")"

  if [ "$STATUS" = "Success" ]; then
    break
  elif [ "$STATUS" = "Failed" ] || [ "$STATUS" = "Cancelled" ] || [ "$STATUS" = "TimedOut" ]; then
    break
  fi
  echo "Current status: $STATUS (waiting 10s... attempt $i/60)"
  sleep 10
done

STDOUT_CONTENT="$(aws ssm get-command-invocation \
  --command-id "$COMMAND_ID" \
  --instance-id "$EC2_INSTANCE_ID" \
  --region "$AWS_REGION" \
  --query "StandardOutputContent" --output text 2>/dev/null || true)"

if [ -n "$STDOUT_CONTENT" ] && [ "$STDOUT_CONTENT" != "None" ]; then
  echo "--- Remote stdout ---"
  echo "$STDOUT_CONTENT"
  echo "---------------------"
fi

if [ "$STATUS" != "Success" ]; then
  echo "ERROR: Deployment command failed on EC2 with status: $STATUS" >&2
  STDERR_CONTENT="$(aws ssm get-command-invocation \
    --command-id "$COMMAND_ID" \
    --instance-id "$EC2_INSTANCE_ID" \
    --region "$AWS_REGION" \
    --query "StandardErrorContent" --output text 2>/dev/null || true)"
  if [ -n "$STDERR_CONTENT" ] && [ "$STDERR_CONTENT" != "None" ]; then
    echo "--- Remote stderr ---" >&2
    echo "$STDERR_CONTENT" >&2
    echo "---------------------" >&2
  fi
  exit 1
fi

echo "Deployment completed successfully on EC2!"
