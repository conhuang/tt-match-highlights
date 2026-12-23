#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-us-east-2}"
DEFAULT_TABLES=("tt_video_editor_jobs" "tt_video_editor_jobs_dev")
GSI_NAME="status-priority-index"
TTL_ATTRIBUTE="expires_at"
TABLES=()
DESCRIBE_ERR_FILE=""

cleanup() {
  if [ -n "$DESCRIBE_ERR_FILE" ]; then
    rm -f "$DESCRIBE_ERR_FILE"
  fi
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage: scripts/setup_jobs_table.sh [--region <aws-region>] [table_name ...]

Idempotently creates/verifies the DynamoDB jobs table(s) used by the durable worker:
  - Partition key: job_id (String)
  - Billing mode:  PAY_PER_REQUEST
  - GSI:           status-priority-index (status HASH S, priority RANGE N, Projection ALL)
  - TTL attribute: expires_at

Defaults:
  --region  $AWS_REGION or us-east-2
  tables    tt_video_editor_jobs tt_video_editor_jobs_dev
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --region)
      if [ $# -lt 2 ]; then
        echo "ERROR: --region requires a value." >&2
        exit 1
      fi
      REGION="$2"
      shift 2
      ;;
    --region=*)
      REGION="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      TABLES+=("$1")
      shift
      ;;
  esac
done

if [ "${#TABLES[@]}" -eq 0 ]; then
  TABLES=("${DEFAULT_TABLES[@]}")
fi

if ! command -v aws >/dev/null 2>&1; then
  echo "ERROR: aws CLI is required but not installed or not in PATH." >&2
  exit 1
fi

print_gsi_update_snippet() {
  local table="$1"
  cat <<EOF
  NOTE: Table '${table}' is missing GSI '${GSI_NAME}'. Run:
    aws dynamodb update-table \\
      --table-name ${table} \\
      --region ${REGION} \\
      --attribute-definitions \\
        AttributeName=status,AttributeType=S \\
        AttributeName=priority,AttributeType=N \\
      --global-secondary-indexes '[
        {
          "Create": {
            "IndexName": "${GSI_NAME}",
            "KeySchema": [
              {"AttributeName": "status", "KeyType": "HASH"},
              {"AttributeName": "priority", "KeyType": "RANGE"}
            ],
            "Projection": {"ProjectionType": "ALL"}
          }
        }
      ]'
EOF
}

ensure_ttl() {
  local table="$1"
  local ttl_status=""
  local ttl_attr=""

  ttl_status="$(aws dynamodb describe-time-to-live \
    --table-name "$table" \
    --region "$REGION" \
    --query "TimeToLiveDescription.TimeToLiveStatus" \
    --output text 2>/dev/null || echo "UNKNOWN")"
  ttl_attr="$(aws dynamodb describe-time-to-live \
    --table-name "$table" \
    --region "$REGION" \
    --query "TimeToLiveDescription.AttributeName" \
    --output text 2>/dev/null || echo "None")"

  if { [ "$ttl_status" = "ENABLED" ] || [ "$ttl_status" = "ENABLING" ]; } && [ "$ttl_attr" = "$TTL_ATTRIBUTE" ]; then
    echo "  TTL on '${TTL_ATTRIBUTE}' is already ${ttl_status} for '${table}'."
    return 0
  fi

  echo "  Enabling TTL on attribute '${TTL_ATTRIBUTE}' for '${table}'..."
  aws dynamodb update-time-to-live \
    --table-name "$table" \
    --time-to-live-specification "Enabled=true,AttributeName=${TTL_ATTRIBUTE}" \
    --region "$REGION" >/dev/null
  echo "  TTL enabled on '${TTL_ATTRIBUTE}' for '${table}'."
}

ensure_table() {
  local table="$1"
  local describe_err=""
  local existing_gsi=""

  DESCRIBE_ERR_FILE="$(mktemp)"
  echo "Checking DynamoDB table '${table}' in region '${REGION}'..."
  if aws dynamodb describe-table --table-name "$table" --region "$REGION" >/dev/null 2>"$DESCRIBE_ERR_FILE"; then
    rm -f "$DESCRIBE_ERR_FILE"
    DESCRIBE_ERR_FILE=""
    echo "  Table '${table}' already exists."
    existing_gsi="$(aws dynamodb describe-table \
      --table-name "$table" \
      --region "$REGION" \
      --query "Table.GlobalSecondaryIndexes[?IndexName=='${GSI_NAME}'].IndexName" \
      --output text 2>/dev/null || echo "")"
    if [ "$existing_gsi" = "$GSI_NAME" ]; then
      echo "  GSI '${GSI_NAME}' is already present."
    else
      print_gsi_update_snippet "$table"
    fi
    ensure_ttl "$table"
    return 0
  fi

  describe_err="$(cat "$DESCRIBE_ERR_FILE" 2>/dev/null || true)"
  rm -f "$DESCRIBE_ERR_FILE"
  DESCRIBE_ERR_FILE=""

  if [[ "$describe_err" != *"ResourceNotFoundException"* ]]; then
    echo "ERROR: Failed to inspect table '${table}' in region '${REGION}':" >&2
    echo "$describe_err" >&2
    exit 1
  fi

  echo "  Creating table '${table}' (PAY_PER_REQUEST, HASH key job_id:S, GSI ${GSI_NAME})..."
  aws dynamodb create-table \
    --table-name "$table" \
    --billing-mode PAY_PER_REQUEST \
    --attribute-definitions \
      AttributeName=job_id,AttributeType=S \
      AttributeName=status,AttributeType=S \
      AttributeName=priority,AttributeType=N \
    --key-schema AttributeName=job_id,KeyType=HASH \
    --global-secondary-indexes '[
      {
        "IndexName": "'"${GSI_NAME}"'",
        "KeySchema": [
          {"AttributeName": "status", "KeyType": "HASH"},
          {"AttributeName": "priority", "KeyType": "RANGE"}
        ],
        "Projection": {"ProjectionType": "ALL"}
      }
    ]' \
    --region "$REGION" >/dev/null

  echo "  Waiting for table '${table}' to become ACTIVE..."
  aws dynamodb wait table-exists \
    --table-name "$table" \
    --region "$REGION"
  echo "  Table '${table}' is ACTIVE."
  ensure_ttl "$table"
}

for table in "${TABLES[@]}"; do
  ensure_table "$table"
done

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text 2>/dev/null || echo "<ACCOUNT_ID>")"
POLICY_RESOURCES=""
for i in "${!TABLES[@]}"; do
  if [ "$i" -gt 0 ]; then
    POLICY_RESOURCES+=$',\n'
  fi
  POLICY_RESOURCES+="        \"arn:aws:dynamodb:${REGION}:${ACCOUNT_ID}:table/${TABLES[$i]}\","
  POLICY_RESOURCES+=$'\n'
  POLICY_RESOURCES+="        \"arn:aws:dynamodb:${REGION}:${ACCOUNT_ID}:table/${TABLES[$i]}/index/*\""
done

echo ""
echo "=== IAM Policy Snippet for tt_video_editor_ec2_role ==="
cat <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "TTVideoEditorJobsTableAccess",
      "Effect": "Allow",
      "Action": [
        "dynamodb:DescribeTable",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
        "dynamodb:Scan"
      ],
      "Resource": [
${POLICY_RESOURCES}
      ]
    }
  ]
}
EOF
echo ""
echo "To attach as an inline policy:"
echo "  aws iam put-role-policy \\"
echo "    --role-name tt_video_editor_ec2_role \\"
echo "    --policy-name TTVideoEditorJobsTableAccess \\"
echo "    --policy-document file:///tmp/jobs-table-policy.json"
