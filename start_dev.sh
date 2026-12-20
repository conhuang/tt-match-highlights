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
export DYNAMODB_JOBS_TABLE_NAME="${DYNAMODB_JOBS_TABLE_NAME:-tt_video_editor_jobs_dev}"
export USE_DURABLE_WORKER="${USE_DURABLE_WORKER:-true}"
export WORK_DIR="${WORK_DIR:-storage/work}"
export STORAGE_TYPE="${STORAGE_TYPE:-s3}"
export S3_BUCKET_NAME="${S3_BUCKET_NAME:-tt-video-editor-storage-test}"
export AWS_REGION="${AWS_REGION:-us-east-2}"
export VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-${GOOGLE_CLIENT_ID:-}}"
export DISABLE_AUTH="${DISABLE_AUTH:-true}"

BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
UVICORN_BIN=".venv/bin/uvicorn"
if [ ! -x "$UVICORN_BIN" ]; then
    UVICORN_BIN="uvicorn"
fi
PYTHON_BIN=".venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    if command -v python3 >/dev/null 2>&1; then
        PYTHON_BIN="python3"
    else
        PYTHON_BIN="python"
    fi
fi

BACKEND_PID=""
WORKER_PID=""
FRONTEND_PID=""
CLEANING_UP=false

stop_pid() {
    local pid="$1"
    local name="$2"
    local timeout="${3:-5}"
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    kill -TERM "$pid" 2>/dev/null || true
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt "$timeout" ]; do
        sleep 1
        waited=$((waited + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "  ${name} (PID ${pid}) did not stop within ${timeout}s; sending SIGKILL..."
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

cleanup() {
    if [ "$CLEANING_UP" = true ]; then
        return 0
    fi
    CLEANING_UP=true
    trap - INT TERM EXIT
    echo ""
    echo "Shutting down development servers..."
    for pid in "$FRONTEND_PID" "$BACKEND_PID" "$WORKER_PID"; do
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    stop_pid "$FRONTEND_PID" "frontend" 3
    stop_pid "$BACKEND_PID" "api" 5
    stop_pid "$WORKER_PID" "worker" 10
    wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

PIDS=()

if [ "$PROD_BUILD" = true ]; then
    # Production-parity mode: compile static bundle into app/static/ and serve via FastAPI
    echo "Building React frontend production bundle into app/static/..."
    (cd frontend && VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-}" npm run build)
    echo ""
    echo "Starting FastAPI Server (Production Static Bundle Mode)..."
    echo "  Database:       $DB_TYPE (Table: $DYNAMODB_TABLE_NAME)"
    echo "  Jobs Table:     $DYNAMODB_JOBS_TABLE_NAME (Durable Worker: $USE_DURABLE_WORKER)"
    echo "  Work Dir:       $WORK_DIR"
    echo "  Storage:        $STORAGE_TYPE (Bucket: $S3_BUCKET_NAME)"
    echo "  Region:         $AWS_REGION"
    echo "  Web App UI:     http://localhost:${BACKEND_PORT}/"
    echo "  Swagger UI:     http://localhost:${BACKEND_PORT}/docs"
    if [ "$USE_DURABLE_WORKER" = "true" ]; then
        mkdir -p "$WORK_DIR"
        "$PYTHON_BIN" -m app.worker &
        WORKER_PID=$!
        PIDS+=("$WORKER_PID")
        echo "  Worker PID:     $WORKER_PID"
    fi
    "$UVICORN_BIN" app.main:app --reload --port "$BACKEND_PORT" &
    BACKEND_PID=$!
    PIDS+=("$BACKEND_PID")
    wait "${PIDS[@]}"
    exit 0
fi

# 2. Fast local dev mode: FastAPI (--reload) + optional durable worker + Vite dev server (HMR with /api proxy)
echo "Starting Development Servers (FastAPI + Vite HMR)..."
echo "  Database:       $DB_TYPE (Table: $DYNAMODB_TABLE_NAME)"
echo "  Jobs Table:     $DYNAMODB_JOBS_TABLE_NAME (Durable Worker: $USE_DURABLE_WORKER)"
echo "  Work Dir:       $WORK_DIR"
echo "  Storage:        $STORAGE_TYPE (Bucket: $S3_BUCKET_NAME)"
echo "  Region:         $AWS_REGION"
echo "  Frontend UI:    http://localhost:${FRONTEND_PORT}/ (Vite HMR)"
echo "  Backend API:    http://localhost:${BACKEND_PORT}/docs (FastAPI)"
echo "  (Tip: run './start_dev.sh --prod-build' to test the compiled app/static/ bundle)"
echo ""

if [ "$USE_DURABLE_WORKER" = "true" ]; then
    mkdir -p "$WORK_DIR"
    "$PYTHON_BIN" -m app.worker &
    WORKER_PID=$!
    PIDS+=("$WORKER_PID")
fi

"$UVICORN_BIN" app.main:app --reload --port "$BACKEND_PORT" &
BACKEND_PID=$!
PIDS+=("$BACKEND_PID")

(cd frontend && \
    VITE_BACKEND_URL="http://localhost:${BACKEND_PORT}" \
    VITE_GOOGLE_CLIENT_ID="${VITE_GOOGLE_CLIENT_ID:-}" \
    npm run dev -- --port "$FRONTEND_PORT") &
FRONTEND_PID=$!
PIDS+=("$FRONTEND_PID")

wait "${PIDS[@]}"
