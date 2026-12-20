# Long-Running Task Hardening Rollout Runbook

This runbook covers the one-time AWS setup, initial migration from single-container `tt_app` to blue-green API containers plus a durable worker container, Nginx upstream migration, rollback steps, `ADMIN_EMAILS` configuration, and operational maintenance for `/var/lib/tt_editor/work`.

## Architecture Summary

| Component | Container / Path | Binding / Mount | Notes |
| --- | --- | --- | --- |
| API slot (blue) | `tt_api_blue` | `127.0.0.1:8001:80` | Stateless FastAPI (`uvicorn app.main:app`), `USE_DURABLE_WORKER=true` |
| API slot (green) | `tt_api_green` | `127.0.0.1:8002:80` | Inactive/active counterpart for zero-downtime swaps |
| Nginx upstream | `/etc/nginx/conf.d/tt_upstream.inc` | `upstream tt_api_backend` | Atomically rewritten during each deploy |
| Durable worker | `tt_worker` | `-v /var/lib/tt_editor/work:/app/work` | Same image, runs `python -m app.worker` |
| Jobs table (prod) | `tt_video_editor_jobs` | `DYNAMODB_JOBS_TABLE_NAME` | `PAY_PER_REQUEST`, hash key `job_id` (`S`), GSI `status-priority-index`, TTL `expires_at` |
| Jobs table (dev) | `tt_video_editor_jobs_dev` | `DYNAMODB_JOBS_TABLE_NAME` | Default in `start_dev.sh` |

## 1. One-Time AWS Setup

### Create DynamoDB Jobs Tables, GSI, and TTL

Run the idempotent setup script with credentials that can manage DynamoDB tables:

```bash
./scripts/setup_jobs_table.sh --region us-east-2
```

By default this creates both `tt_video_editor_jobs` and `tt_video_editor_jobs_dev` (pass explicit table names to restrict) with:

- Billing mode: `PAY_PER_REQUEST`
- Primary key: `job_id` (`S`, `HASH`)
- GSI: `status-priority-index` (`status` `S` `HASH`, `priority` `N` `RANGE`, `ProjectionType=ALL`)
- TTL enabled on `expires_at` (terminal jobs expire automatically after 14 days)

If a table already existed before `status-priority-index` was added, the script prints the exact `aws dynamodb update-table` command to backfill the GSI. Re-run `setup_jobs_table.sh` afterwards to verify the GSI and TTL status.

### Attach IAM Policy

The script prints an IAM policy JSON snippet granting:

- `dynamodb:DescribeTable`
- `dynamodb:GetItem`
- `dynamodb:PutItem`
- `dynamodb:UpdateItem`
- `dynamodb:DeleteItem`
- `dynamodb:Query`
- `dynamodb:Scan`

on both `arn:aws:dynamodb:<region>:<account>:table/<table>` and `arn:aws:dynamodb:<region>:<account>:table/<table>/index/*`.

Save the printed JSON (for example to `/tmp/jobs-table-policy.json`) and attach it to `tt_video_editor_ec2_role`:

```bash
aws iam put-role-policy \
  --role-name tt_video_editor_ec2_role \
  --policy-name TTVideoEditorJobsTableAccess \
  --policy-document file:///tmp/jobs-table-policy.json
```

Verify table status, GSI, TTL, and role policy before deploying:

```bash
aws dynamodb describe-table --table-name tt_video_editor_jobs --region us-east-2 \
  --query "{Status:Table.TableStatus,GSIs:Table.GlobalSecondaryIndexes[].IndexName}"
aws dynamodb describe-time-to-live --table-name tt_video_editor_jobs --region us-east-2
aws iam list-role-policies --role-name tt_video_editor_ec2_role
```

### Configure `ADMIN_EMAILS`

`GET /api/admin/worker-status` fails closed with `403 Forbidden` when auth is enabled and the caller's email is not listed in the comma-separated `ADMIN_EMAILS` environment variable.

- `deploy.sh` forwards `ADMIN_EMAILS` into both the API and worker containers (defaulting to `""`).
- Pass `ADMIN_EMAILS="admin@example.com"` when running `./deploy.sh` manually, or wire `ADMIN_EMAILS: ${{ vars.ADMIN_EMAILS || secrets.ADMIN_EMAILS }}` in `.github/workflows/deploy.yml` so admin status checks stay enabled across CI deploys.

## 2. First-Deploy Migration (`tt_app` -> Blue/Green + `tt_worker`)

Merging to `main` triggers `.github/workflows/deploy.yml`, which tags and pushes both `:<git-sha>` and `:latest` and invokes `./deploy.sh` via AWS SSM with `IMAGE_TAG=${{ github.sha }}`.

On the first hardened deploy, `deploy.sh` executes these steps on EC2:

1. Logs in to ECR and pulls the target image (`:$IMAGE_TAG`).
2. Creates `/var/lib/tt_editor/work` (`chmod 755`).
3. Sees neither `tt_api_blue` nor `tt_api_green` running, so it selects `tt_api_blue` on port `8001`.
4. Starts `tt_api_blue` bound to `127.0.0.1:8001:80` with `USE_DURABLE_WORKER=true`, `WORK_DIR=/app/work`, `DYNAMODB_JOBS_TABLE_NAME=tt_video_editor_jobs`, and `ADMIN_EMAILS`.
5. Polls `http://127.0.0.1:8001/api/health` up to 30 times (2s interval). When `USE_DURABLE_WORKER=true`, it also verifies `worker.status != "unavailable"` so an unreachable jobs table fails loudly before Nginx cutover. On failure, it prints the last 50 log lines, removes the candidate container, and exits leaving `tt_app` live.
6. Writes `/etc/nginx/conf.d/tt_upstream.inc` atomically, migrates `/etc/nginx/conf.d/tt_video_editor.conf` (details below), validates with `nginx -t`, asserts via `nginx -T` that active config contains `proxy_pass http://tt_api_backend`, reloads with `nginx -s reload`, and smoke-checks `http://127.0.0.1/api/health`.
7. Stops and removes legacy `tt_app` with a 30s grace period (`docker stop -t 30 tt_app`).
8. Logs worker queue metrics (`mode`, `queued_jobs`, `active_jobs`) from `/api/health`.
9. Starts `tt_worker` with `-v /var/lib/tt_editor/work:/app/work` and verifies it remains running after 3s.
10. Runs `docker image prune -f`.

Subsequent deploys alternate cleanly between `tt_api_blue` (`8001`) and `tt_api_green` (`8002`), stopping the old API slot with a 30s drain grace and stopping any replaced `tt_worker` with a 60s grace period for SIGTERM checkpointing.

## 3. Nginx Upstream Migration Details

`deploy.sh` manages two Nginx files:

- `/etc/nginx/conf.d/tt_upstream.inc`: atomically overwritten via temp file + `mv`:
  ```nginx
  upstream tt_api_backend {
      server 127.0.0.1:<8001-or-8002>;
  }
  ```
- `/etc/nginx/conf.d/tt_video_editor.conf`: idempotently migrated **once** if present:
  - Backs up the existing file to `/etc/nginx/conf.d/tt_video_editor.conf.bak`.
  - Prepends `include /etc/nginx/conf.d/tt_upstream.inc;` if neither `tt_upstream.inc` nor `upstream tt_api_backend` is already present in `/etc/nginx/nginx.conf` or `/etc/nginx/conf.d/*.conf`.
  - Rewrites `proxy_pass http://127.0.0.1:8000;` to `proxy_pass http://tt_api_backend;`.

If `nginx -t` fails, `nginx -T` does not contain an active `proxy_pass http://tt_api_backend` directive, `nginx -s reload` fails, or the post-reload smoke check against `http://127.0.0.1/api/health` fails, `deploy.sh` automatically restores the previous `tt_upstream.inc` (or removes it if newly created), restores `/etc/nginx/conf.d/tt_video_editor.conf.bak` if migrated, reloads the restored config if a reload already ran, removes the candidate API container, and exits non-zero.

## 4. Rollback Procedure

### Automatic Failure Rollback

- If the candidate API container fails `/api/health` within 60s (or reports `worker.status == "unavailable"` when `USE_DURABLE_WORKER=true`), it is deleted and the active slot remains untouched.
- If Nginx validation, `nginx -T` verification, reload, or the `http://127.0.0.1/api/health` smoke check fails, the previous upstream/site config is restored (and reloaded if necessary) and the candidate container is deleted.

### Manual Rollback to a Previous Image Tag

Because CI pushes immutable `:<git-sha>` tags to ECR, roll back by re-running `deploy.sh` with the last good SHA:

```bash
IMAGE_TAG=<previous-good-sha> ./deploy.sh
```

To inspect the generated remote script without touching EC2 or AWS:

```bash
DRY_RUN=true IMAGE_TAG=<previous-good-sha> ./deploy.sh | bash -n
```

### Disabling the Durable Worker (In-Process Fallback)

Deploying with `USE_DURABLE_WORKER=false` automatically stops and removes any existing `tt_worker` container (with a 60s SIGTERM checkpoint grace period) after the API slot cuts over:

```bash
USE_DURABLE_WORKER=false IMAGE_TAG=<sha> ./deploy.sh
```

### Emergency Revert to Pre-Worker Single Container

If you must revert all the way back to a pre-hardening image that expects port `8000` and has no `app.worker`:

1. On EC2 (via SSM Session Manager), stop the blue-green containers and worker:
   ```bash
   docker stop -t 60 tt_worker || true && docker rm tt_worker || true
   docker stop -t 30 tt_api_blue tt_api_green || true && docker rm tt_api_blue tt_api_green || true
   ```
2. Restore the original Nginx config backup and reload:
   ```bash
   cp -a /etc/nginx/conf.d/tt_video_editor.conf.bak /etc/nginx/conf.d/tt_video_editor.conf
   rm -f /etc/nginx/conf.d/tt_upstream.inc
   nginx -t && nginx -s reload
   ```
3. Run the old image as `tt_app` bound to `8000:80`.

## 5. Disk Monitoring & Cleanup for `/var/lib/tt_editor/work`

Because `tt_worker` mounts `/var/lib/tt_editor/work:/app/work`, intermediate job artifacts survive container restarts and deployments. Monitor disk usage periodically on EC2:

```bash
df -h /var/lib/tt_editor/work
du -sh /var/lib/tt_editor/work/* 2>/dev/null || true
```

Before removing any directories under `/var/lib/tt_editor/work`, verify no active jobs are using them via `/api/health` (`worker.active_jobs == 0`) or the jobs table. To clear orphaned directories older than 7 days:

```bash
find /var/lib/tt_editor/work -mindepth 1 -maxdepth 1 -mtime +7 -print
# After verifying those job IDs are terminal in tt_video_editor_jobs:
find /var/lib/tt_editor/work -mindepth 1 -maxdepth 1 -mtime +7 -exec rm -rf {} +
```

## 6. `SKIP_WORKER_RESTART` Override

In GitHub Actions, `.github/workflows/deploy.yml` inspects `git diff --name-only ${{ github.event.before }} ${{ github.sha }}` (with `fetch-depth: 0`):

- If **every** changed file is under `frontend/` or `docs/`, CI sets `SKIP_WORKER_RESTART=true` so the blue-green API containers pick up updated static assets without interrupting `tt_worker`.
- If the diff fails, is empty, has no valid `before` SHA, or touches any file outside `frontend/` and `docs/`, CI safely defaults to `SKIP_WORKER_RESTART=false`.
- Even when `SKIP_WORKER_RESTART=true`, `deploy.sh` still starts `tt_worker` if it is not currently running.

Manual overrides:

```bash
# Deploy API only without restarting a running tt_worker
SKIP_WORKER_RESTART=true IMAGE_TAG=<sha> ./deploy.sh

# Force a graceful 60s checkpoint restart of tt_worker
SKIP_WORKER_RESTART=false IMAGE_TAG=<sha> ./deploy.sh
```

## 7. Post-Deploy Verification

```bash
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
cat /etc/nginx/conf.d/tt_upstream.inc
curl -sf http://127.0.0.1/api/health
docker logs --tail 50 tt_worker
```
