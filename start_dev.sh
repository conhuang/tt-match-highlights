#!/bin/bash
set -e

PROD_BUILD=false
for arg in "$@"; do
    case "$arg" in
        --prod-build)
            PROD_BUILD=true
            ;;
    esac
done
if [ "${DEV_MODE:-}" = "prod-build" ]; then
    PROD_BUILD=true
fi

# 1. Find the environment file (prefer .env.dev, fallback to .env)
ENV_FILE=""
if [ -f .env.dev ]; then
    ENV_FILE=".env.dev"
elif [ -f .env ]; then
    ENV_FILE=".env"
fi

if [ -n "$ENV_FILE" ]; then
    echo "  Config:    Loading from $ENV_FILE"
    set -a
    source "$ENV_FILE"
    set +a
fi

# Ensure default configurations if not overridden by the env file
export DB_TYPE="${DB_TYPE:-dynamodb}"
export DYNAMODB_TABLE_NAME="${DYNAMODB_TABLE_NAME:-tt_video_editor_matches_dev}"
export STORAGE_TYPE="${STORAGE_TYPE:-s3}"
export S3_BUCKET_NAME="${S3_BUCKET_NAME:-tt-video-editor-storage-test}"
export AWS_REGION="${AWS_REGION:-us-east-2}"
export VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-$GOOGLE_CLIENT_ID}"
export DISABLE_AUTH="${DISABLE_AUTH:-true}"

BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
UVICORN_BIN=".venv/bin/uvicorn"
if [ ! -x "$UVICORN_BIN" ]; then
    UVICORN_BIN="uvicorn"
fi

if [ "$PROD_BUILD" = true ]; then
    # Legacy/production-parity mode: compile static bundle into app/static/ and serve via FastAPI
    echo "Building React frontend production bundle into app/static/..."
    (cd frontend && VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-$GOOGLE_CLIENT_ID}" npm run build)
    echo ""
    echo "Starting FastAPI Server (Production Static Bundle Mode)..."
    echo "  Database:  $DB_TYPE (Table: $DYNAMODB_TABLE_NAME)"
    echo "  Storage:   $STORAGE_TYPE (Bucket: $S3_BUCKET_NAME)"
    echo "  Region:    $AWS_REGION"
    echo "  Web App UI: http://localhost:${BACKEND_PORT}/"
    echo "  Swagger UI: http://localhost:${BACKEND_PORT}/docs"
    exec "$UVICORN_BIN" app.main:app --reload --port "$BACKEND_PORT"
fi

# 2. Fast local dev mode: FastAPI (--reload) + Vite dev server (HMR with /api proxy)
echo "Starting Development Servers (FastAPI + Vite HMR)..."
echo "  Database:    $DB_TYPE (Table: $DYNAMODB_TABLE_NAME)"
echo "  Storage:     $STORAGE_TYPE (Bucket: $S3_BUCKET_NAME)"
echo "  Region:      $AWS_REGION"
echo "  Frontend UI: http://localhost:${FRONTEND_PORT}/ (Vite HMR)"
echo "  Backend API: http://localhost:${BACKEND_PORT}/docs (FastAPI)"
echo "  (Tip: run './start_dev.sh --prod-build' to test the compiled app/static/ bundle)"
echo ""

BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
    echo ""
    echo "Shutting down development servers..."
    if [ -n "$FRONTEND_PID" ] && kill -0 "$FRONTEND_PID" 2>/dev/null; then
        kill "$FRONTEND_PID" 2>/dev/null || true
    fi
    if [ -n "$BACKEND_PID" ] && kill -0 "$BACKEND_PID" 2>/dev/null; then
        kill "$BACKEND_PID" 2>/dev/null || true
    fi
    wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

"$UVICORN_BIN" app.main:app --reload --port "$BACKEND_PORT" &
BACKEND_PID=$!

(cd frontend && \
    VITE_BACKEND_URL="http://localhost:${BACKEND_PORT}" \
    VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-$GOOGLE_CLIENT_ID}" \
    npm run dev -- --port "$FRONTEND_PORT") &
FRONTEND_PID=$!

wait "$BACKEND_PID" "$FRONTEND_PID"
