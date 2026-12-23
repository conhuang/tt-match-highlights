import os
import json
import logging
import tempfile
import threading
from collections import deque
from io import BytesIO
from datetime import datetime
from fastapi import FastAPI, UploadFile, File, HTTPException, status, Request, BackgroundTasks, Depends, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional

from app.models import Match, MatchCreate, MatchUpdate, RenderCreate, RenderJob, RenderOptions, YouTubeUploadRequest
from app.database import get_db_repository
from app.storage import get_storage_provider

logger = logging.getLogger(__name__)

app = FastAPI(title="Table Tennis Highlights API")

DEFAULT_UPLOAD_PART_EXPIRATION = 21600  # 6 hours
ALLOWED_VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".avi")


def _validate_video_extension(filename: str) -> str:
    """Normalizes and validates a video filename extension against the allowed formats."""
    ext = os.path.splitext(filename)[1].lower() or ".mp4"
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported video format. Please upload MP4, MOV, MKV, or AVI."
        )
    return ext


def _get_admin_emails() -> set:
    """Parses ADMIN_EMAILS into a set of lowercased email addresses."""
    raw = os.getenv("ADMIN_EMAILS", "")
    if not raw.strip():
        return set()
    return {email.strip().strip('"').strip("'").lower() for email in raw.split(",") if email.strip()}


# Initialize database repository and storage provider
db = get_db_repository()
storage = get_storage_provider()
job_repo = None


def is_durable_worker_enabled() -> bool:
    """Returns True when long-running tasks are dispatched to the durable queue and worker process."""
    return os.getenv("USE_DURABLE_WORKER", "true").strip().lower() not in ("false", "0", "no", "off")


def _get_job_repo():
    """Lazily initializes and caches the JobRepository so imports succeed without queue configuration."""
    global job_repo
    if job_repo is None:
        from app.jobs import get_job_repository
        job_repo = get_job_repository()
    return job_repo


@app.on_event("startup")
def compile_typescript_locally():
    """Autogenerates app.js from app.ts on server startup if tsc is installed locally."""
    if os.getenv("STORAGE_TYPE", "local") == "local":
        import subprocess
        try:
            # Check if tsc command is available
            subprocess.run(["tsc", "--version"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ts_path = os.path.join("app", "static", "app.ts")
            if os.path.exists(ts_path):
                print(f"TypeScript: Autogenerating app.js from {ts_path}...")
                subprocess.run([
                    "tsc", ts_path,
                    "--target", "es6",
                    "--module", "es2015",
                    "--removeComments",
                    "--skipLibCheck"
                ], check=True)
                print("TypeScript: Compilation completed successfully!")
        except Exception:
            pass

def cleanup_interrupted_renders_on_startup():
    """
    On server startup (legacy in-process mode only), scans for any render jobs that were left in
    'rendering' or 'pending' status when the previous container/process died or restarted, and marks
    them as interrupted.
    """
    try:
        matches = db.list_matches()
        for m_dict in matches:
            renders = m_dict.get("renders") or []
            updated = False
            for r in renders:
                if not isinstance(r, dict):
                    continue
                if r.get("status") in ("rendering", "pending"):
                    r["status"] = "failed"
                    r["stage"] = "Cancelled"
                    r["progress"] = 0
                    r["error"] = "Render interrupted by server restart. Please retry."
                    updated = True
                yt = r.get("youtube_upload")
                if isinstance(yt, dict) and yt.get("status") == "uploading":
                    yt["status"] = "failed"
                    yt["stage"] = "Interrupted"
                    yt["error"] = "YouTube upload interrupted by server restart. Please retry."
                    updated = True
            if updated:
                db.update_match_fields(m_dict["id"], {"renders": renders})
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Startup render cleanup encountered an error: {e}")


@app.on_event("startup")
def run_legacy_startup_render_cleanup():
    """Runs in-process interrupted render cleanup only when durable worker mode is disabled."""
    if not is_durable_worker_enabled():
        cleanup_interrupted_renders_on_startup()


def cleanup_stale_preview_temp_files(temp_dir: Optional[str] = None) -> int:
    """Removes stale *_720p.mp4 and *_480p.mp4 preview temp files left behind by a previous crash."""
    target_dir = temp_dir or tempfile.gettempdir()
    removed = 0
    try:
        if not os.path.isdir(target_dir):
            return 0
        for entry in os.listdir(target_dir):
            if entry.endswith("_720p.mp4") or entry.endswith("_480p.mp4"):
                full_path = os.path.join(target_dir, entry)
                if os.path.isfile(full_path):
                    try:
                        os.remove(full_path)
                        removed += 1
                    except OSError:
                        pass
    except Exception as e:
        logger.warning(f"Startup preview temp cleanup encountered an error: {e}")
    return removed

@app.on_event("startup")
def cleanup_stale_previews_on_startup():
    """On server startup, cleans up stale temporary preview MP4 files only in legacy in-process mode."""
    if is_durable_worker_enabled():
        return
    removed = cleanup_stale_preview_temp_files()
    if removed:
        logger.info(f"Startup cleanup removed {removed} stale preview temp file(s).")

from fastapi.responses import FileResponse

# Mount local storage folder if it exists (allows local video playback)
local_storage_dir = os.getenv("LOCAL_STORAGE_DIR", "storage")
if os.path.exists(local_storage_dir):
    app.mount("/static/videos", StaticFiles(directory=local_storage_dir), name="videos")

# Mount static frontend files
static_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "static"))
os.makedirs(static_dir, exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")

from fastapi.responses import HTMLResponse, FileResponse

@app.get("/privacy", response_class=HTMLResponse)
def serve_privacy_policy():
    """Serves the public Privacy Policy page required for Google OAuth and YouTube API verification."""
    from app.legal_pages import render_privacy_policy_html
    return HTMLResponse(content=render_privacy_policy_html())


@app.get("/terms", response_class=HTMLResponse)
def serve_terms_of_service():
    """Serves the public Terms of Service page required for Google OAuth and YouTube API verification."""
    from app.legal_pages import render_terms_of_service_html
    return HTMLResponse(content=render_terms_of_service_html())


@app.get("/")
@app.get("/login")
@app.get("/matches")
@app.get("/matches/{match_id}")
def serve_spa_frontend(match_id: Optional[str] = None):
    """Serves the single-page React frontend for all client-side routes."""
    index_file = os.path.join("app", "static", "index.html")
    if os.path.exists(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            html = f.read()
        google_client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip().strip('"').strip("'")
        if google_client_id:
            script_tag = f"<script>window.GOOGLE_CLIENT_ID = {json.dumps(google_client_id)};</script>"
            html = html.replace("<head>", f"<head>{script_tag}")
        return HTMLResponse(content=html)
    return {"message": "Hello World from FastAPI Backend!"}


from app.auth import get_current_user

@app.get("/api/version")
def get_version():
    """Returns application version information, deployed commit SHA, and deployment timestamp."""
    return {
        "version": os.getenv("APP_VERSION", "1.0.0"),
        "commit": os.getenv("GIT_COMMIT_SHA", "development"),
        "environment": os.getenv("ENVIRONMENT", "production"),
        "timestamp": os.getenv("DEPLOYMENT_TIMESTAMP", "unknown")
    }


@app.get("/api/health")
def get_health():
    """Unauthenticated readiness endpoint for blue-green deploy checks."""
    durable = is_durable_worker_enabled()
    mode = "durable" if durable else "in_process"
    worker_info = {"mode": mode}
    try:
        if durable:
            stats = _get_job_repo().get_queue_stats()
            worker_info["queued_jobs"] = int(stats.get("queued_jobs", 0))
            worker_info["active_jobs"] = int(stats.get("active_jobs", 0))
        else:
            from app.render_adapter import has_active_renders
            with _preview_lock:
                queued_previews = len(_preview_queue)
                active_preview = 1 if _preview_active_match_id else 0
            worker_info["queued_jobs"] = queued_previews
            worker_info["active_jobs"] = active_preview + (1 if has_active_renders() else 0)
    except Exception as e:
        logger.warning(f"Health check failed to retrieve worker stats: {e}")
        worker_info["status"] = "unavailable"

    return {
        "status": "ok",
        "version": os.getenv("APP_VERSION", "1.0.0"),
        "commit": os.getenv("GIT_COMMIT_SHA", "development"),
        "worker": worker_info,
    }


@app.get("/api/admin/worker-status")
def get_worker_status(current_user: dict = Depends(get_current_user)):
    """Returns detailed worker queue statistics for authorized administrators."""
    if current_user.get("authenticated") is not False:
        admin_emails = _get_admin_emails()
        user_email = (current_user.get("email") or "").strip().lower()
        if not admin_emails or user_email not in admin_emails:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access Denied: Administrator privileges are required."
            )

    durable = is_durable_worker_enabled()
    mode = "durable" if durable else "in_process"
    if durable:
        try:
            stats = dict(_get_job_repo().get_queue_stats())
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Worker queue unavailable: {str(e)}"
            )
        stats["mode"] = mode
        return stats

    from app.render_adapter import ACTIVE_RENDER_JOBS, _render_state_lock
    with _render_state_lock:
        active_render_ids = list(ACTIVE_RENDER_JOBS)
    with _preview_lock:
        queued_previews = len(_preview_queue)
        active_preview = _preview_active_match_id
    active_items = [{"type": "render", "render_id": rid} for rid in active_render_ids]
    if active_preview:
        active_items.append({"type": "preview", "match_id": active_preview})
    return {
        "mode": mode,
        "queued_jobs": queued_previews,
        "active_jobs": len(active_items),
        "active": active_items,
    }

@app.get("/api/auth/verify")
def verify_auth(current_user: dict = Depends(get_current_user)):
    """Verifies user authentication and email whitelist status."""
    return current_user


@app.get("/api/auth/config")
def get_auth_config():
    """Returns public authentication configuration (Google Client ID, beta whitelist status, and YouTube upload config)."""
    from app.auth import get_allowed_emails
    google_client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip().strip('"').strip("'")
    google_client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip().strip('"').strip("'")
    disable_auth = os.getenv("DISABLE_AUTH", "false").lower() in ("true", "1", "yes")
    return {
        "google_client_id": google_client_id,
        "auth_enabled": bool(get_allowed_emails()) and not disable_auth,
        "youtube_upload_enabled": bool(google_client_id),
        "youtube_auth_mode": "code" if (google_client_id and google_client_secret) else "token",
    }




# --- Schemas for Multipart Upload ---
class MultipartInit(BaseModel):
    filename: str
    file_size: int

class MultipartPart(BaseModel):
    PartNumber: int
    ETag: str

class MultipartComplete(BaseModel):
    upload_id: str
    parts: List[MultipartPart]
    original_filename: str

class MultipartRefreshUrls(BaseModel):
    upload_id: str
    original_filename: str
    file_size: int
    part_numbers: Optional[List[int]] = None

# --- Matches API Endpoints ---

def _verify_match_owner(match: Match, current_user: dict):
    """Enforces strict ownership authorization for match access."""
    if not isinstance(current_user, dict):
        return
    if current_user.get("authenticated") is False:
        return
    user_email = current_user.get("email", "").strip().lower()
    owner_email = (match.owner_username or "").strip().lower()
    if user_email and owner_email and user_email != owner_email:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: You do not have permission to access this match record."
        )

@app.post("/api/matches", response_model=Match, status_code=status.HTTP_201_CREATED)
def create_match(match_in: MatchCreate, current_user: dict = Depends(get_current_user)):
    """Creates a new match metadata record in the database."""
    match = Match(
        name=match_in.name,
        player1=match_in.player1,
        player2=match_in.player2,
        owner_username=current_user.get("email", "admin"),
        owner_id=current_user.get("sub")
    )
    created = db.create_match(match.model_dump())
    return Match.model_validate(created)

@app.get("/api/matches", response_model=List[Match])
def list_matches(current_user: dict = Depends(get_current_user)):
    """Lists all match records belonging to the authenticated user."""
    records = db.list_matches()
    matches = [Match.model_validate(r) for r in records]
    if current_user.get("authenticated") is False:
        user_matches = matches
    else:
        user_email = current_user.get("email", "").strip().lower()
        user_matches = [m for m in matches if (m.owner_username or "").strip().lower() == user_email]
    
    return [_enrich_match_urls(m) for m in user_matches]

def _invalidate_match_url_cache(match: Match) -> None:
    """Invalidates cached pre-signed URLs for all storage keys belonging to a match."""
    invalidate = getattr(storage, "invalidate_url_cache", None)
    if not callable(invalidate):
        return
    if match.video_filename:
        invalidate(f"uploads/{match.video_filename}")
    if match.preview_video_filename:
        invalidate(f"previews/{match.preview_video_filename}")
    if getattr(match, "preview_video_480p_filename", None):
        invalidate(f"previews/{match.preview_video_480p_filename}")
    if match.rendered_video_filename:
        invalidate(f"renders/{match.rendered_video_filename}")
    for r in match.renders:
        if r.filename:
            invalidate(f"renders/{r.filename}")


def _enrich_match_urls(match: Match, include_urls: bool = True, refresh_urls: bool = False) -> dict:
    """Generates temporary pre-signed S3 playback URLs (or local paths) for a match and its renders."""
    from app.scoring import compute_match_analytics

    response_data = match.model_dump()
    response_data["stats"] = compute_match_analytics(
        events=match.events or [],
        player1=match.player1,
        player2=match.player2,
        first_server=match.first_server or "player1"
    )

    if not include_urls:
        return response_data

    if refresh_urls:
        _invalidate_match_url_cache(match)

    is_s3 = (os.getenv("STORAGE_TYPE") == "s3")

    video_url = None
    if match.video_filename:
        if is_s3:
            video_url = storage.get_download_url(f"uploads/{match.video_filename}")
        else:
            video_url = f"/api/matches/{match.id}/stream"

    preview_video_url = None
    if match.preview_video_filename:
        if is_s3:
            preview_video_url = storage.get_download_url(f"previews/{match.preview_video_filename}")
        else:
            preview_video_url = f"/api/matches/{match.id}/preview"
    elif match.video_filename:
        preview_video_url = f"/api/matches/{match.id}/preview"

    rendered_url = None
    if match.rendered_video_filename:
        rendered_url = storage.get_download_url(f"renders/{match.rendered_video_filename}")

    enriched_renders = []
    for r in match.renders:
        r_dict = r.model_dump()
        if r.filename:
            r_dict["video_url"] = storage.get_download_url(f"renders/{r.filename}")
        enriched_renders.append(r_dict)

    preview_resolutions = {}

    # 480p preview URL
    if getattr(match, "preview_video_480p_filename", None):
        if is_s3:
            preview_resolutions["480p"] = storage.get_download_url(f"previews/{match.preview_video_480p_filename}")
        else:
            preview_resolutions["480p"] = f"/api/matches/{match.id}/preview?res=480p"
    elif match.preview_video_filename or match.video_filename:
        preview_resolutions["480p"] = f"/api/matches/{match.id}/preview?res=480p"

    # 720p preview URL (reuse already-resolved preview_video_url in S3 mode to avoid duplicate signing)
    if match.preview_video_filename:
        if is_s3:
            preview_resolutions["720p"] = preview_video_url
        else:
            preview_resolutions["720p"] = f"/api/matches/{match.id}/preview?res=720p"
    elif match.video_filename and (match.height or 0) > 720:
        preview_resolutions["720p"] = f"/api/matches/{match.id}/preview?res=720p"

    # Original Source URL
    if video_url:
        preview_resolutions["original"] = video_url

    response_data["video_url"] = video_url
    response_data["preview_video_url"] = preview_video_url
    response_data["preview_resolutions"] = preview_resolutions
    response_data["rendered_video_url"] = rendered_url
    response_data["renders"] = enriched_renders
    return response_data

@app.get("/api/matches/{match_id}")
def get_match(
    match_id: str,
    background_tasks: BackgroundTasks,
    refresh_urls: bool = Query(False),
    current_user: dict = Depends(get_current_user)
):
    """Retrieves a single match details along with temporary pre-signed playback URLs."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    return _enrich_match_urls(match, include_urls=True, refresh_urls=refresh_urls)

from app.render_adapter import execute_render_job

@app.post("/api/matches/{match_id}/renders", status_code=status.HTTP_202_ACCEPTED)
def create_render_job(match_id: str, render_create: RenderCreate, background_tasks: BackgroundTasks, current_user: dict = Depends(get_current_user)):
    """Triggers an asynchronous background render job for a match."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    if not match.events:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot render a match without logged events.")
    if not match.video_filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot render a match without an uploaded raw video.")

    r_options = render_create.options or RenderOptions()
    if r_options.highlights_only:
        highlight_count = sum(1 for e in match.events if getattr(e, "isHighlight", False))
        if highlight_count == 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No highlighted rallies tagged in this match.")

    render_type = render_create.type or ("highlights" if r_options.highlights_only else "full_match")
    default_label = "Highlights Reel" if r_options.highlights_only else "Full Scored Match"
    render_label = render_create.label or default_label

    durable = is_durable_worker_enabled()
    new_job = RenderJob(
        type=render_type,
        label=render_label,
        options=r_options,
        status="queued" if durable else "rendering",
        progress=0,
        stage="Queued for worker" if durable else "Queued in background",
        created_at=datetime.utcnow().isoformat() + "Z"
    )

    match.renders.append(new_job)
    db.update_match_fields(match_id, {"renders": [r.model_dump() for r in match.renders]})

    if durable:
        try:
            _get_job_repo().enqueue_job(
                job_type="render",
                match_id=match_id,
                priority=1,
                render_id=new_job.id,
                dedup_key=f"render:{new_job.id}",
                payload={"match_id": match_id, "render_id": new_job.id},
            )
        except Exception as e:
            logger.error(f"Failed to enqueue durable render job {new_job.id} for match {match_id}: {e}")
            new_job.status = "failed"
            new_job.stage = "Queue Error"
            new_job.error = f"Failed to enqueue render job: {str(e)}"
            new_job.completed_at = datetime.utcnow().isoformat() + "Z"
            db.update_match_fields(match_id, {"renders": [r.model_dump() for r in match.renders]})
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to enqueue render job: {str(e)}"
            )
    else:
        # Legacy in-process background execution
        background_tasks.add_task(execute_render_job, match_id, new_job.id, db, storage)

    job_dict = new_job.model_dump()
    return job_dict


@app.get("/api/matches/{match_id}/renders")
def list_match_renders(match_id: str, current_user: dict = Depends(get_current_user)):
    """Lists all render jobs for a match along with playback/download URLs."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    enriched = _enrich_match_urls(match)
    return enriched.get("renders", [])


@app.get("/api/matches/{match_id}/renders/{render_id}/status")
def get_render_job_status(match_id: str, render_id: str, current_user: dict = Depends(get_current_user)):
    """Returns status and progress of a specific render job."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    target_job = None
    for r in match.renders:
        if r.id == render_id:
            target_job = r
            break

    if not target_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"RenderJob {render_id} not found.")

    job_dict = target_job.model_dump()
    if target_job.filename:
        job_dict["video_url"] = storage.get_download_url(f"renders/{target_job.filename}")
    return job_dict


@app.delete("/api/matches/{match_id}/renders/{render_id}")
def delete_render_job(match_id: str, render_id: str, current_user: dict = Depends(get_current_user)):
    """Deletes a specific render job and its output video file from storage."""
    from app.render_adapter import renders_update_lock
    from app.youtube_uploader import cancel_youtube_upload

    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    target_job = next((r for r in match.renders if r.id == render_id), None)
    if not target_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"RenderJob {render_id} not found.")

    if is_durable_worker_enabled():
        try:
            _get_job_repo().request_cancel(match_id=match_id, render_id=render_id)
        except Exception as e:
            logger.warning(f"Failed to cancel background job before deleting render {render_id} for match {match_id}: {e}")

    # Cancel any in-flight YouTube upload for this render before deleting storage/DB record
    if target_job.youtube_upload and target_job.youtube_upload.status == "uploading":
        cancel_youtube_upload(match_id, render_id, db)

    with renders_update_lock:
        fresh_record = db.get_match(match_id)
        if not fresh_record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")
        fresh_match = Match.model_validate(fresh_record)
        remaining_renders = [r for r in fresh_match.renders if r.id != render_id]
        db.update_match_fields(match_id, {"renders": [r.model_dump() for r in remaining_renders]})

    if target_job.filename:
        storage.delete_file(f"renders/{target_job.filename}")

    return {"status": "success", "message": f"RenderJob {render_id} deleted."}


@app.post("/api/matches/{match_id}/renders/{render_id}/cancel")
def cancel_render_job_endpoint(match_id: str, render_id: str, current_user: dict = Depends(get_current_user)):
    """Cancels an active or queued render job and coordinates cross-process worker termination."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    from app.render_adapter import ACTIVE_RENDER_JOBS, RUNNING_PROCESSES, cancel_render_job

    if not is_durable_worker_enabled():
        cancel_render_job(match_id, render_id, db)
        return {"status": "cancelling", "message": f"RenderJob {render_id} cancelled."}

    target_job = next((r for r in match.renders if r.id == render_id), None)
    if not target_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"RenderJob {render_id} not found.")

    repo = _get_job_repo()
    repo.request_cancel(match_id=match_id, render_id=render_id)

    running_jobs = [
        j for j in repo.list_jobs(status="running", match_id=match_id, job_type="render")
        if j.get("render_id") == render_id
    ]

    in_process_active = (render_id in ACTIVE_RENDER_JOBS) or (render_id in RUNNING_PROCESSES)
    if in_process_active:
        cancel_render_job(match_id, render_id, db)
        return {"status": "cancelling", "message": f"RenderJob {render_id} cancelled."}

    fresh_record = db.get_match(match_id) or record
    fresh_renders = list(fresh_record.get("renders") or [])
    now_iso = datetime.utcnow().isoformat() + "Z"
    updated = False
    for r in fresh_renders:
        if isinstance(r, dict) and r.get("id") == render_id:
            if r.get("status") not in ("completed", "failed"):
                if running_jobs:
                    r["stage"] = "Cancelling..."
                else:
                    r["status"] = "failed"
                    r["stage"] = "Cancelled"
                    r["progress"] = 0
                    r["error"] = "Render job cancelled by user."
                    r["completed_at"] = now_iso
                updated = True
            break

    if updated:
        db.update_match_fields(match_id, {"renders": fresh_renders})

    return {"status": "cancelling", "message": f"RenderJob {render_id} cancelled."}


@app.post("/api/matches/{match_id}/renders/{render_id}/youtube", status_code=status.HTTP_202_ACCEPTED)
def upload_render_to_youtube(
    match_id: str,
    render_id: str,
    upload_req: YouTubeUploadRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    """
    Initiates a stateless server-to-YouTube resumable upload for a completed render.
    Exchanges the user's one-time Google OAuth code (or uses a short-lived GIS access token),
    opens a YouTube resumable session synchronously to surface auth/quota errors immediately,
    and streams the video bytes from storage to YouTube in the background without storing tokens.
    """
    from app.youtube_uploader import (
        YouTubeUploadError,
        exchange_google_auth_code,
        execute_youtube_upload,
        initiate_resumable_upload,
        release_youtube_upload_reservation,
        try_reserve_youtube_upload,
        update_youtube_upload_status,
    )

    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    target_job = next((r for r in match.renders if r.id == render_id), None)
    if not target_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"RenderJob {render_id} not found.")

    if target_job.status != "completed" or not target_job.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only completed rendered videos can be uploaded to YouTube.",
        )

    auth_code = (upload_req.auth_code or "").strip()
    access_token = (upload_req.access_token or "").strip()
    if not auth_code and not access_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google YouTube authorization is required (missing auth_code or access_token).",
        )

    if target_job.youtube_upload and target_job.youtube_upload.status == "uploading":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A YouTube upload is already in progress for this rendered video.",
        )

    if not try_reserve_youtube_upload(render_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A YouTube upload is already in progress for this rendered video.",
        )

    remote_key = f"renders/{target_job.filename}"
    content_type = "video/mp4"
    try:
        total_size = storage.get_object_size(remote_key)
        if not total_size or total_size <= 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Rendered video file is missing from storage.",
            )

        if auth_code:
            resolved_token = exchange_google_auth_code(auth_code)
        else:
            resolved_token = access_token

        upload_url = initiate_resumable_upload(
            access_token=resolved_token,
            title=upload_req.title,
            description=upload_req.description,
            privacy_status=upload_req.privacy_status,
            total_size=total_size,
            tags=upload_req.tags,
            content_type=content_type,
        )

        now_iso = datetime.utcnow().isoformat() + "Z"
        updated_info = update_youtube_upload_status(
            match_id,
            render_id,
            db,
            status="uploading",
            progress=0,
            stage="Starting upload to YouTube...",
            title=upload_req.title.strip(),
            privacy_status=upload_req.privacy_status,
            video_id=None,
            video_url=None,
            studio_url=None,
            error=None,
            started_at=now_iso,
            completed_at=None,
        )
        if updated_info is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"RenderJob {render_id} not found.",
            )
    except YouTubeUploadError as exc:
        release_youtube_upload_reservation(render_id)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except HTTPException:
        release_youtube_upload_reservation(render_id)
        raise
    except Exception as exc:
        release_youtube_upload_reservation(render_id)
        logger.error(f"Unexpected error initializing YouTube upload for {match_id}/{render_id}: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to initialize YouTube upload session.",
        )

    background_tasks.add_task(
        execute_youtube_upload,
        match_id,
        render_id,
        remote_key,
        upload_url,
        total_size,
        db,
        storage,
        content_type=content_type,
    )

    job_dict = target_job.model_dump()
    job_dict["youtube_upload"] = updated_info.model_dump()
    if target_job.filename:
        job_dict["video_url"] = storage.get_download_url(remote_key)
    return job_dict


@app.post("/api/matches/{match_id}/renders/{render_id}/youtube/cancel")
def cancel_youtube_upload_endpoint(
    match_id: str,
    render_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Cancels an active YouTube upload for a specific render job."""
    from app.youtube_uploader import cancel_youtube_upload

    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    target_job = next((r for r in match.renders if r.id == render_id), None)
    if not target_job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"RenderJob {render_id} not found.")

    cancelled = cancel_youtube_upload(match_id, render_id, db)
    if not cancelled:
        return {"status": "noop", "message": f"No active YouTube upload in progress for RenderJob {render_id}."}
    return {"status": "cancelled", "message": f"YouTube upload for RenderJob {render_id} cancelled."}

def _apply_match_update(
    match_id: str,
    match_update: MatchUpdate,
    current_user: dict,
    include_urls: bool = True
) -> dict:
    """Applies partial or full match updates using targeted DB writes and optional URL enrichment."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )

    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    old_p1 = match.player1
    old_p2 = match.player2

    update_data = match_update.model_dump(exclude_unset=True)
    fields_to_persist = {}

    # Update matching fields directly from match_update object, preserving Pydantic classes
    for field in update_data.keys():
        value = getattr(match_update, field)
        if value is not None:
            setattr(match, field, value)
            fields_to_persist[field] = update_data[field]

    # Propagate player name changes to existing events list
    p1_changed = match.player1 != old_p1
    p2_changed = match.player2 != old_p2
    events_modified = "events" in fields_to_persist
    if (p1_changed or p2_changed) and match.events:
        for event in match.events:
            if p1_changed:
                if event.winner == old_p1:
                    event.winner = match.player1
                if event.timeout_player == old_p1:
                    event.timeout_player = match.player1
            if p2_changed:
                if event.winner == old_p2:
                    event.winner = match.player2
                if event.timeout_player == old_p2:
                    event.timeout_player = match.player2
        events_modified = True

    # Recalculate scores and game numbers if events list was modified or player names changed
    if events_modified and match.events:
        from app.scoring import compute_scores_and_games
        match.events = compute_scores_and_games(match.events, match.player1, match.player2)

    if events_modified:
        fields_to_persist["events"] = [e.model_dump() for e in match.events]

    # Persist only changed fields to avoid overwriting concurrent renders/previews or full-item rewrites
    if set(fields_to_persist.keys()) == {"events"}:
        updated = db.update_match_events(match_id, fields_to_persist["events"])
    elif fields_to_persist:
        updated = db.update_match_fields(match_id, fields_to_persist)
    else:
        updated = record

    updated_match = Match.model_validate(updated)
    return _enrich_match_urls(updated_match, include_urls=include_urls)


@app.put("/api/matches/{match_id}")
def update_match(
    match_id: str,
    match_update: MatchUpdate,
    include_urls: bool = Query(True),
    current_user: dict = Depends(get_current_user)
):
    """Updates match details or event logs in the database (supports ?include_urls=false to avoid re-signing S3 URLs)."""
    return _apply_match_update(match_id, match_update, current_user, include_urls=include_urls)


@app.patch("/api/matches/{match_id}")
def patch_match(
    match_id: str,
    match_update: MatchUpdate,
    include_urls: bool = Query(False),
    current_user: dict = Depends(get_current_user)
):
    """Applies incremental/partial match updates without re-signing S3 URLs by default."""
    return _apply_match_update(match_id, match_update, current_user, include_urls=include_urls)


# --- S3 Direct Multipart Upload Endpoints ---

def _get_user_storage_prefix(target) -> str:
    """Returns user-scoped directory prefix (owner_id or owner_username)."""
    if isinstance(target, Match):
        prefix = target.owner_id or target.owner_username or "admin"
    elif isinstance(target, dict):
        prefix = target.get("sub") or target.get("email") or "admin"
    else:
        prefix = "admin"
    return prefix.strip().lower()

@app.post("/api/matches/{match_id}/upload/initialize")
def initialize_multipart(match_id: str, init_data: MultipartInit, current_user: dict = Depends(get_current_user)):
    """Initiates a multipart upload and generates pre-signed URLs for each chunk."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
        
    ext = _validate_video_extension(init_data.filename)
        
    user_prefix = _get_user_storage_prefix(match)
    unique_storage_name = f"{user_prefix}/{match_id}{ext}"
    remote_path = f"uploads/{unique_storage_name}"
    media_types = {".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo"}
    content_type = media_types.get(ext, "video/mp4")
    
    try:
        # 1. Start the upload session on S3 or local mock
        upload_id = storage.initiate_multipart_upload(remote_path, content_type=content_type)
        
        # 2. Determine chunk size (default: 50MB per chunk)
        chunk_size = 50 * 1024 * 1024
        file_size = init_data.file_size
        num_parts = (file_size + chunk_size - 1) // chunk_size
        if num_parts == 0:
            num_parts = 1
            
        # 3. Generate pre-signed part upload URLs (6-hour expiration)
        parts = []
        for part_num in range(1, num_parts + 1):
            url = storage.generate_presigned_upload_part_url(
                remote_name=remote_path,
                upload_id=upload_id,
                part_number=part_num,
                expiration=DEFAULT_UPLOAD_PART_EXPIRATION,
            )
            parts.append({
                "PartNumber": part_num,
                "UploadUrl": url
            })
            
        return {
            "upload_id": upload_id,
            "parts": parts,
            "unique_filename": unique_storage_name,
            "original_filename": init_data.filename
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to initialize upload: {str(e)}"
        )


@app.post("/api/matches/{match_id}/upload/refresh-urls")
def refresh_multipart_urls(
    match_id: str,
    refresh_data: MultipartRefreshUrls,
    current_user: dict = Depends(get_current_user),
):
    """Regenerates fresh 6-hour pre-signed upload URLs for all or selected multipart upload parts."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    if refresh_data.file_size < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="file_size must be non-negative."
        )

    ext = _validate_video_extension(refresh_data.original_filename)

    chunk_size = 50 * 1024 * 1024
    num_parts = max(1, (refresh_data.file_size + chunk_size - 1) // chunk_size)
    if refresh_data.part_numbers is not None:
        target_parts = sorted({p for p in refresh_data.part_numbers if 1 <= p <= num_parts})
        if not target_parts:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No valid part_numbers provided for this file size."
            )
    else:
        target_parts = list(range(1, num_parts + 1))

    user_prefix = _get_user_storage_prefix(match)
    unique_storage_name = f"{user_prefix}/{match_id}{ext}"
    remote_path = f"uploads/{unique_storage_name}"

    try:
        parts = []
        for part_num in target_parts:
            url = storage.generate_presigned_upload_part_url(
                remote_name=remote_path,
                upload_id=refresh_data.upload_id,
                part_number=part_num,
                expiration=DEFAULT_UPLOAD_PART_EXPIRATION,
            )
            parts.append({
                "PartNumber": part_num,
                "UploadUrl": url
            })
        return {
            "upload_id": refresh_data.upload_id,
            "parts": parts,
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to refresh upload URLs: {str(e)}"
        )

from fastapi.responses import FileResponse, StreamingResponse

_preview_lock = threading.Lock()
_preview_cond = threading.Condition(_preview_lock)
_preview_exec_lock = threading.Lock()
_preview_queue: deque = deque()
_preview_queued_set: set = set()
_preview_hints: dict = {}
_preview_active_match_id: Optional[str] = None
_preview_worker_thread: Optional[threading.Thread] = None
_active_preview_cancel_event: Optional[threading.Event] = None
_active_preview_process = None


def _set_active_preview_process(proc) -> None:
    """Tracks the currently running preview FFmpeg process and terminates it if preemption is already active."""
    global _active_preview_process
    with _preview_lock:
        _active_preview_process = proc
        cancel_evt = _active_preview_cancel_event
        if proc is not None and cancel_evt is not None and cancel_evt.is_set():
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass


def preempt_active_preview() -> None:
    """Signals cancellation and terminates any active preview FFmpeg subprocess when a render job starts."""
    with _preview_lock:
        if _active_preview_cancel_event is not None:
            _active_preview_cancel_event.set()
        proc = _active_preview_process
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                logger.info("Preempted active preview FFmpeg process for incoming render job.")
        except Exception as e:
            logger.warning(f"Failed to terminate active preview FFmpeg process: {e}")


def _ensure_preview_worker_locked() -> None:
    """Starts the single background preview worker thread if not already running. Caller must hold _preview_lock."""
    global _preview_worker_thread
    if _preview_worker_thread is None or not _preview_worker_thread.is_alive():
        _preview_worker_thread = threading.Thread(
            target=_preview_worker_loop,
            name="preview-generator-worker",
            daemon=True,
        )
        _preview_worker_thread.start()


def resume_preview_worker() -> None:
    """Wakes the preview worker once all active render jobs have finished."""
    with _preview_cond:
        if _preview_queue:
            _ensure_preview_worker_locked()
        _preview_cond.notify_all()


def _preview_worker_loop() -> None:
    """Single background worker draining the deduplicated FIFO preview queue, yielding immediately to renders."""
    global _preview_active_match_id
    from app.render_adapter import has_active_renders

    while True:
        with _preview_cond:
            while not _preview_queue or has_active_renders():
                if _preview_queue and has_active_renders():
                    _preview_cond.wait(timeout=1.0)
                else:
                    _preview_cond.wait()

            match_id = _preview_queue.popleft()
            _preview_queued_set.discard(match_id)
            local_file_hint = _preview_hints.pop(match_id, None)
            _preview_active_match_id = match_id

        try:
            result = _run_match_previews(match_id, local_file_hint=local_file_hint)
        finally:
            with _preview_cond:
                if _preview_active_match_id == match_id:
                    _preview_active_match_id = None
        if result == "preempted":
            with _preview_cond:
                if match_id not in _preview_queued_set:
                    _preview_queue.appendleft(match_id)
                    _preview_queued_set.add(match_id)


def enqueue_match_previews(match_id: str, local_file_hint: Optional[str] = None) -> bool:
    """Enqueues a match onto the deduplicated FIFO preview generation queue and wakes the worker thread."""
    with _preview_cond:
        if match_id in _preview_queued_set or _preview_active_match_id == match_id:
            return False
        _preview_queue.append(match_id)
        _preview_queued_set.add(match_id)
        if local_file_hint:
            _preview_hints[match_id] = local_file_hint
        _ensure_preview_worker_locked()
        _preview_cond.notify_all()
        return True


def _run_match_previews(match_id: str, local_file_hint: Optional[str] = None) -> str:
    """Generates missing 720p/480p previews for a match under _preview_exec_lock. Returns status string."""
    global _preview_active_match_id, _active_preview_cancel_event
    from app.render_adapter import has_active_renders

    with _preview_exec_lock:
        run_cancel_event = threading.Event()
        with _preview_lock:
            if has_active_renders():
                logger.info(f"Deferring preview generation for {match_id}: active render job is in progress.")
                return "preempted"
            _active_preview_cancel_event = run_cancel_event
            _preview_active_match_id = match_id

        preview_720_local = None
        preview_480_local = None
        try:
            record = db.get_match(match_id)
            if not record:
                return "skipped"
            match = Match.model_validate(record)
            if not match.video_filename:
                return "skipped"

            has_720 = bool(match.preview_video_filename)
            has_480 = bool(match.preview_video_480p_filename)
            if has_720 and has_480:
                return "skipped"
            if has_480 and match.height is not None and 0 < match.height <= 720:
                return "skipped"

            from app.video_utils import extract_video_metadata, generate_preview
            from app.storage import S3StorageProvider

            user_prefix = _get_user_storage_prefix(match)
            remote_video = f"uploads/{match.video_filename}"

            # Determine source input
            video_input = None
            if local_file_hint and os.path.exists(local_file_hint):
                video_input = local_file_hint
            elif isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3":
                video_input = storage.get_download_url(remote_video, expiration=7200)
            else:
                video_input = storage.get_local_path(remote_video)

            if not video_input:
                logger.error(f"Cannot resolve source video for match {match_id}")
                return "error"

            # Extract metadata if needed
            src_height = match.height or 0
            if not src_height or src_height == 0:
                meta = extract_video_metadata(video_input)
                extracted_height = meta.get("height")
                src_height = extracted_height or 1080
                match.height = src_height
                match.width = meta.get("width")
                match.duration = meta.get("duration")
                match.fps = meta.get("fps")
                if meta and any(meta.get(k) is not None for k in ("fps", "duration", "width", "height")):
                    try:
                        db.update_match_metadata(
                            match_id,
                            fps=meta.get("fps"),
                            duration=meta.get("duration"),
                            width=meta.get("width"),
                            height=extracted_height,
                        )
                    except Exception as meta_err:
                        logger.warning(f"Failed to persist extracted metadata for match {match_id}: {meta_err}")

            preview_720_local = os.path.join(tempfile.gettempdir(), f"{match_id}_720p.mp4")
            preview_480_local = os.path.join(tempfile.gettempdir(), f"{match_id}_480p.mp4")

            # Generate 720p if missing and source is > 720
            new_720_filename = None
            generated_720 = False
            if not has_720 and src_height > 720:
                if run_cancel_event.is_set() or has_active_renders():
                    logger.info(f"Preempted preview generation for {match_id} before 720p: render job active.")
                    return "preempted"
                generated_720 = generate_preview(
                    video_input,
                    preview_720_local,
                    720,
                    cancel_event=run_cancel_event,
                    active_process_hook=_set_active_preview_process,
                )
                if run_cancel_event.is_set() or has_active_renders():
                    logger.info(f"Preempted preview generation for {match_id} during 720p: render job active.")
                    return "preempted"
                if generated_720:
                    new_720_filename = f"{user_prefix}/{match_id}_720p.mp4"
                    if storage.upload_file(preview_720_local, f"previews/{new_720_filename}"):
                        db.update_match_previews(match_id, preview_720=new_720_filename)
                        has_720 = True
                    else:
                        logger.warning(f"Failed to upload 720p preview for match {match_id}; skipping DB update.")
                        new_720_filename = None

            # Generate 480p if missing
            new_480_filename = None
            if not has_480:
                if run_cancel_event.is_set() or has_active_renders():
                    logger.info(f"Preempted preview generation for {match_id} before 480p: render job active.")
                    return "preempted"
                if generated_720 and os.path.exists(preview_720_local):
                    input_for_480 = preview_720_local
                elif not (local_file_hint and os.path.exists(local_file_hint)) and (
                    isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3"
                ) and not generated_720 and not has_720 and src_height > 720:
                    # 720p transcode failed after potentially spending significant time; invalidate cache & refresh S3 URL
                    invalidate = getattr(storage, "invalidate_url_cache", None)
                    if callable(invalidate):
                        invalidate(remote_video)
                    input_for_480 = storage.get_download_url(remote_video, expiration=7200) or video_input
                else:
                    input_for_480 = video_input
                generated_480 = generate_preview(
                    input_for_480,
                    preview_480_local,
                    480,
                    cancel_event=run_cancel_event,
                    active_process_hook=_set_active_preview_process,
                )
                if run_cancel_event.is_set() or has_active_renders():
                    logger.info(f"Preempted preview generation for {match_id} during 480p: render job active.")
                    return "preempted"
                if generated_480:
                    new_480_filename = f"{user_prefix}/{match_id}_480p.mp4"
                    if storage.upload_file(preview_480_local, f"previews/{new_480_filename}"):
                        db.update_match_previews(match_id, preview_480=new_480_filename)
                        has_480 = True
                    else:
                        logger.warning(f"Failed to upload 480p preview for match {match_id}; skipping DB update.")
                        new_480_filename = None

            if new_720_filename or new_480_filename:
                logger.info(f"Generated previews for match {match_id}: 720p={new_720_filename}, 480p={new_480_filename}")
            return "completed"
        except Exception as e:
            logger.error(f"ensure_match_previews failed for match {match_id}: {e}")
            return "error"
        finally:
            _set_active_preview_process(None)
            temp_root = os.path.abspath(tempfile.gettempdir())
            for f in (preview_720_local, preview_480_local):
                if not f:
                    continue
                try:
                    if os.path.exists(f) and os.path.abspath(f).startswith(temp_root):
                        os.remove(f)
                except OSError:
                    pass
            with _preview_lock:
                if _active_preview_cancel_event is run_cancel_event:
                    _active_preview_cancel_event = None
                if _preview_active_match_id == match_id:
                    _preview_active_match_id = None


def ensure_match_previews(match_id: str, local_file_hint: Optional[str] = None):
    """Ensures 720p and 480p preview videos exist for a match, generating them on-demand if missing."""
    with _preview_lock:
        if _preview_active_match_id == match_id:
            return
        if match_id in _preview_queued_set:
            try:
                _preview_queue.remove(match_id)
            except ValueError:
                pass
            _preview_queued_set.discard(match_id)
            _preview_hints.pop(match_id, None)

    result = _run_match_previews(match_id, local_file_hint=local_file_hint)
    if result == "preempted":
        enqueue_match_previews(match_id)


from app.render_adapter import register_render_lifecycle_hooks
register_render_lifecycle_hooks(
    on_start=preempt_active_preview,
    on_idle=resume_preview_worker,
)


def process_post_upload_tasks(match_id: str, remote_path: str, local_file_path: str):
    """
    Background task to extract video metadata, run FastStart optimization (in local mode
    or when ENABLE_S3_FASTSTART=true), and generate browser-playable previews asynchronously.
    Skipping raw S3 downloads by default protects small instances (e.g. t4g.small) from
    multi-GB disk spikes since editing uses FastStart MP4 previews and renders stream from S3.
    """
    from app.storage import S3StorageProvider
    from app.video_utils import extract_video_metadata, optimize_video_for_faststart
    from app.job_queue import post_upload_semaphore

    is_s3 = isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3"
    enable_s3_faststart = os.getenv("ENABLE_S3_FASTSTART", "false").strip().lower() in ("true", "1", "yes")
    downloaded_s3_file = False

    with post_upload_semaphore:
        try:
            probe_target = None
            preview_hint = None

            if is_s3:
                if enable_s3_faststart:
                    parent_dir = os.path.dirname(local_file_path)
                    if parent_dir:
                        os.makedirs(parent_dir, exist_ok=True)
                    downloaded_s3_file = True
                    if storage.download_file(remote_path, local_file_path):
                        if optimize_video_for_faststart(local_file_path):
                            storage.upload_file(local_file_path, remote_path)
                        probe_target = local_file_path
                        preview_hint = local_file_path
                else:
                    probe_target = storage.get_download_url(remote_path, expiration=3600)
            elif os.path.exists(local_file_path):
                optimize_video_for_faststart(local_file_path)
                probe_target = local_file_path
                preview_hint = local_file_path

            if probe_target:
                meta = extract_video_metadata(probe_target)
                if meta and any(meta.get(k) is not None for k in ("fps", "duration", "width", "height")):
                    db.update_match_metadata(
                        match_id,
                        fps=meta.get("fps"),
                        duration=meta.get("duration"),
                        width=meta.get("width"),
                        height=meta.get("height"),
                    )

            # Ensure 720p and 480p previews are generated before any S3 temp cleanup
            ensure_match_previews(match_id, local_file_hint=preview_hint)
        except Exception as e:
            logger.error(f"Background post-processing failed for match {match_id}: {e}")
        finally:
            if is_s3 and downloaded_s3_file:
                for temp_path in (
                    local_file_path,
                    f"{local_file_path}.faststart.mp4",
                    f"{local_file_path}.faststart.mov",
                ):
                    try:
                        if temp_path and os.path.exists(temp_path):
                            os.remove(temp_path)
                    except OSError as cleanup_err:
                        logger.warning(f"Failed to remove temporary S3 file {temp_path}: {cleanup_err}")

def _enqueue_post_upload_if_durable(match_id: str, remote_path: str, local_file_path: str) -> None:
    """Enqueues a durable post_upload job, recording failure state on the match if enqueueing fails."""
    try:
        _get_job_repo().enqueue_job(
            job_type="post_upload",
            match_id=match_id,
            priority=2,
            dedup_key=f"post_upload:{match_id}",
            payload={
                "remote_path": remote_path,
                "local_file_path": local_file_path,
            },
        )
    except Exception as e:
        logger.error(f"Failed to enqueue durable post_upload job for match {match_id}: {e}")
        try:
            db.update_match_fields(match_id, {
                "post_processing_status": "failed",
                "post_processing_stage": "Failed to queue optimization",
            })
        except Exception as db_err:
            logger.warning(f"Failed to update post_processing_status after enqueue error for {match_id}: {db_err}")


def _is_no_such_upload_error(exc: Exception) -> bool:
    """Returns True if an exception indicates S3 NoSuchUpload (e.g., already completed)."""
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = str(resp.get("Error", {}).get("Code", ""))
        if code == "NoSuchUpload":
            return True
    return "NoSuchUpload" in str(exc)


@app.post("/api/matches/{match_id}/upload/complete")
def complete_multipart(match_id: str, complete_data: MultipartComplete, background_tasks: BackgroundTasks, current_user: dict = Depends(get_current_user)):
    """Completes the multipart upload idempotently and queues post-processing tasks."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
        
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    
    orig_filename = complete_data.original_filename
    ext = _validate_video_extension(orig_filename)
    user_prefix = _get_user_storage_prefix(match)
    unique_storage_name = f"{user_prefix}/{match_id}{ext}"
    remote_path = f"uploads/{unique_storage_name}"

    local_base = getattr(storage, "base_dir", "storage")
    local_file_path = os.path.join(local_base, remote_path)

    # Idempotency check: if already recorded and present in storage, succeed without re-completing
    if match.video_filename == unique_storage_name and storage.object_exists(remote_path):
        return {
            "id": match_id,
            "video_filename": unique_storage_name,
            "original_filename": match.original_filename or orig_filename,
            "status": "upload_successful",
            "idempotent": True,
        }
    
    # Convert Pydantic parts to raw dict list for boto3/local uploader
    parts_list = [p.model_dump() for p in complete_data.parts]
    
    try:
        success = storage.complete_multipart_upload(
            remote_name=remote_path,
            upload_id=complete_data.upload_id,
            parts=parts_list
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to finalize video upload. The storage provider returned success=False."
            )
    except HTTPException:
        raise
    except Exception as e:
        if _is_no_such_upload_error(e) and storage.object_exists(remote_path):
            if match.video_filename != unique_storage_name:
                durable = is_durable_worker_enabled()
                fields_to_update = {
                    "video_filename": unique_storage_name,
                    "original_filename": orig_filename,
                }
                if durable:
                    fields_to_update["post_processing_status"] = "queued"
                    fields_to_update["post_processing_stage"] = "Queued for optimization"
                db.update_match_fields(match_id, fields_to_update)
                if durable:
                    _enqueue_post_upload_if_durable(match_id, remote_path, local_file_path)
                else:
                    background_tasks.add_task(process_post_upload_tasks, match_id, remote_path, local_file_path)
            return {
                "id": match_id,
                "video_filename": unique_storage_name,
                "original_filename": match.original_filename or orig_filename,
                "status": "upload_successful",
                "idempotent": True,
            }
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to finalize video upload: {str(e)}"
        )

    durable = is_durable_worker_enabled()
    fields_to_update = {
        "video_filename": unique_storage_name,
        "original_filename": orig_filename,
    }
    if durable:
        fields_to_update["post_processing_status"] = "queued"
        fields_to_update["post_processing_stage"] = "Queued for optimization"
    db.update_match_fields(match_id, fields_to_update)

    # Schedule FastStart optimization and metadata extraction
    if durable:
        _enqueue_post_upload_if_durable(match_id, remote_path, local_file_path)
    else:
        background_tasks.add_task(process_post_upload_tasks, match_id, remote_path, local_file_path)

    return {
        "id": match_id,
        "video_filename": unique_storage_name,
        "original_filename": orig_filename,
        "status": "upload_successful"
    }

@app.get("/api/matches/{match_id}/upload/parts")
def list_parts(match_id: str, upload_id: str, original_filename: str, current_user: dict = Depends(get_current_user)):
    """Lists already uploaded parts for an active multipart upload session."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    user_prefix = _get_user_storage_prefix(match)
    ext = _validate_video_extension(original_filename)
    unique_storage_name = f"{user_prefix}/{match_id}{ext}"
    remote_path = f"uploads/{unique_storage_name}"
    
    try:
        parts = storage.list_parts(remote_name=remote_path, upload_id=upload_id)
        return {"parts": parts}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to query uploaded parts: {str(e)}"
        )
    
@app.api_route("/api/matches/{match_id}/stream", methods=["GET", "HEAD"])
def stream_match_video(match_id: str, request: Request):
    """Serves the uploaded video with S3 pre-signed redirects or byte-range streaming without full file downloads."""
    record = db.get_match(match_id)
    if not record or not record.get("video_filename"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match video not found.")

    remote_name = f"uploads/{record['video_filename']}"

    # 1. If using S3, ALWAYS redirect directly to S3 pre-signed URL for native S3 byte-range streaming
    from app.storage import S3StorageProvider
    if isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3":
        presigned_url = storage.get_download_url(remote_name)
        if presigned_url:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url=presigned_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    # 2. Stream requested range directly from storage (S3 boto3 stream or Local iterator) without downloading file to disk
    range_header = request.headers.get("range")
    stream_data = storage.get_object_stream(remote_name, range_header=range_header)

    if not stream_data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video file missing on server or storage bucket.")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": stream_data.get("content_type", "video/mp4"),
    }
    if stream_data.get("content_length") is not None:
        headers["Content-Length"] = str(stream_data["content_length"])
    if stream_data.get("content_range"):
        headers["Content-Range"] = stream_data["content_range"]

    if request.method == "HEAD":
        from fastapi.responses import Response
        return Response(status_code=stream_data["status_code"], headers=headers)

    if "body" in stream_data:
        def s3_iter():
            body = stream_data["body"]
            for chunk in body.iter_chunks(chunk_size=512 * 1024):
                yield chunk
        return StreamingResponse(s3_iter(), status_code=stream_data["status_code"], headers=headers)
    elif "iter" in stream_data:
        return StreamingResponse(stream_data["iter"], status_code=stream_data["status_code"], headers=headers)
    else:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to stream video content.")


def _schedule_match_previews(match_id: str, background_tasks: BackgroundTasks) -> None:
    """Enqueues durable preview generation when enabled, otherwise schedules legacy in-process generation."""
    if is_durable_worker_enabled():
        try:
            _get_job_repo().enqueue_job(
                job_type="preview",
                match_id=match_id,
                priority=3,
                dedup_key=f"preview:{match_id}",
                payload={"match_id": match_id},
            )
        except Exception as e:
            logger.warning(f"Failed to enqueue durable preview job for match {match_id}: {e}")
    else:
        background_tasks.add_task(enqueue_match_previews, match_id)


@app.api_route("/api/matches/{match_id}/preview", methods=["GET", "HEAD"])
def stream_match_preview(match_id: str, request: Request, background_tasks: BackgroundTasks, res: Optional[str] = Query(None)):
    """Serves the 480p or 720p scaled-down preview video or falls back to the original video stream."""
    record = db.get_match(match_id)
    if not record or not record.get("video_filename"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match video not found.")

    if res == "original":
        return stream_match_video(match_id, request)

    from app.storage import S3StorageProvider
    preview_720 = record.get("preview_video_filename")
    preview_480 = record.get("preview_video_480p_filename")
    target_filename = None
    queued_preview = False

    height = record.get("height")
    if res == "480p":
        target_filename = preview_480 or preview_720
        if not preview_480 and ((height or 0) > 480 or not height):
            _schedule_match_previews(match_id, background_tasks)
            queued_preview = True
    else:  # 720p or default
        target_filename = preview_720 or preview_480
        if res in (None, "720p") and not preview_720 and ((height or 0) > 720 or not height):
            _schedule_match_previews(match_id, background_tasks)
            queued_preview = True

    if target_filename:
        preview_remote = f"previews/{target_filename}"
        if isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3":
            presigned_url = storage.get_download_url(preview_remote)
            if presigned_url:
                from fastapi.responses import RedirectResponse
                return RedirectResponse(url=presigned_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
        
        range_header = request.headers.get("range")
        stream_data = storage.get_object_stream(preview_remote, range_header=range_header)
        if stream_data:
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Type": stream_data.get("content_type", "video/mp4"),
            }
            if stream_data.get("content_length") is not None:
                headers["Content-Length"] = str(stream_data["content_length"])
            if stream_data.get("content_range"):
                headers["Content-Range"] = stream_data["content_range"]
            if request.method == "HEAD":
                from fastapi.responses import Response
                return Response(status_code=stream_data["status_code"], headers=headers)
            if "body" in stream_data:
                def s3_iter():
                    for chunk in stream_data["body"].iter_chunks(chunk_size=512 * 1024):
                        yield chunk
                return StreamingResponse(s3_iter(), status_code=stream_data["status_code"], headers=headers)
            elif "iter" in stream_data:
                return StreamingResponse(stream_data["iter"], status_code=stream_data["status_code"], headers=headers)

    # Fall back to standard match video stream and auto-trigger preview generation in background
    needs_preview_for_res = (
        ((height or 0) > 480 or not height)
        if res == "480p"
        else ((height or 0) > 720 or not height)
    )
    if not queued_preview and needs_preview_for_res:
        _schedule_match_previews(match_id, background_tasks)
    return stream_match_video(match_id, request)

@app.get("/api/matches/{match_id}/thumbnail")
def get_match_thumbnail(match_id: str, time: float = 0.0):
    """Returns a JPEG frame snapshot at the requested timestamp in seconds."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Match with ID {match_id} not found.")
        
    match = Match.model_validate(record)
    if not match.video_filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Match does not have an uploaded video yet.")
        
    from app.storage import S3StorageProvider
    is_s3 = isinstance(storage, S3StorageProvider) or os.getenv("STORAGE_TYPE") == "s3"

    temp_thumb_dir = os.path.join(tempfile.gettempdir(), "tt_thumbs")
    os.makedirs(temp_thumb_dir, exist_ok=True)
    thumb_path = os.path.join(temp_thumb_dir, f"{match_id}_{int(time * 100)}.jpg")
    
    if not os.path.exists(thumb_path):
        if is_s3:
            video_source = storage.get_download_url(f"uploads/{match.video_filename}", expiration=600)
            if not video_source:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Video file missing on server or storage bucket."
                )
        else:
            local_base = getattr(storage, "base_dir", "storage")
            local_path = os.path.join(local_base, "uploads", match.video_filename)
            if not os.path.exists(local_path):
                success_download = storage.download_file(f"uploads/{match.video_filename}", local_path)
                if not success_download or not os.path.exists(local_path):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Video file missing on server or storage bucket."
                    )
            video_source = local_path

        from app.video_utils import generate_frame_thumbnail
        success = generate_frame_thumbnail(video_source, thumb_path, timestamp=time)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to generate frame thumbnail."
            )
            
    return FileResponse(thumb_path, media_type="image/jpeg")


@app.post("/api/matches/{match_id}/upload/abort")
def abort_multipart(
    match_id: str,
    upload_id: str,
    original_filename: str,
    current_user: dict = Depends(get_current_user),
):
    """Aborts a multipart upload and deletes all uploaded temporary chunks."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)
    user_prefix = _get_user_storage_prefix(match)
    ext = _validate_video_extension(original_filename)
    unique_storage_name = f"{user_prefix}/{match_id}{ext}"
    remote_path = f"uploads/{unique_storage_name}"
    
    success = storage.abort_multipart_upload(
        remote_name=remote_path,
        upload_id=upload_id
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to abort multipart upload."
        )
    return {"status": "success", "message": "Multipart upload aborted."}

# --- Local Storage Part Upload Uploader (Mock API) ---
@app.put("/api/matches/upload/part")
async def upload_local_part(upload_id: str, part_number: int, request: Request):
    """Endpoint used ONLY by local storage provider to write temporary chunks."""
    body = await request.body()
    success = storage.save_upload_part(
        upload_id=upload_id,
        part_number=part_number,
        file_obj=BytesIO(body)
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to save part data."
        )
    return {"status": "success", "PartNumber": part_number, "ETag": f"local-etag-{part_number}"}

@app.delete("/api/matches/{match_id}")
def delete_match(match_id: str, current_user: dict = Depends(get_current_user)):
    """Deletes a match and cleans up its video files from storage."""
    record = db.get_match(match_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Match with ID {match_id} not found."
        )
    match = Match.model_validate(record)
    _verify_match_owner(match, current_user)

    if is_durable_worker_enabled():
        try:
            _get_job_repo().request_cancel(match_id=match_id)
        except Exception as e:
            logger.warning(f"Failed to cancel background jobs before deleting match {match_id}: {e}")
    
    # Delete associated files from storage (deduplicated)
    keys_to_delete = []
    if match.video_filename:
        keys_to_delete.append(f"uploads/{match.video_filename}")
    if match.preview_video_filename:
        keys_to_delete.append(f"previews/{match.preview_video_filename}")
    if match.preview_video_480p_filename:
        keys_to_delete.append(f"previews/{match.preview_video_480p_filename}")
    if match.rendered_video_filename:
        keys_to_delete.append(f"renders/{match.rendered_video_filename}")
    from app.youtube_uploader import cancel_youtube_upload
    for render_job in (match.renders or []):
        if render_job.youtube_upload and render_job.youtube_upload.status == "uploading":
            cancel_youtube_upload(match_id, render_job.id, db)
        if render_job.filename:
            keys_to_delete.append(f"renders/{render_job.filename}")

    deleted_keys = set()
    for remote_key in keys_to_delete:
        if remote_key not in deleted_keys:
            storage.delete_file(remote_key)
            deleted_keys.add(remote_key)
        
    # Delete metadata record
    success = db.delete_match(match_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to remove match metadata."
        )
        
    return {"status": "success", "message": "Match and associated files deleted."}
