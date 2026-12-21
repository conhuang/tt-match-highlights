import logging
import os
import shutil
import signal
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Callable, List, Optional, Tuple

import shortuuid

from app.database import DatabaseRepository, get_db_repository
from app.jobs import JobRepository, get_job_repository
from app.models import Match
from app.render_adapter import execute_render_job, update_render_job_status
from app.storage import StorageProvider, get_storage_provider
from app.video_utils import (
    extract_video_metadata,
    generate_preview,
    is_mp4_faststart,
    optimize_video_for_faststart,
)

logger = logging.getLogger(__name__)


def get_work_dir() -> str:
    """Returns persistent worker scratch directory configured via WORK_DIR env var."""
    return os.getenv("WORK_DIR", os.path.join("storage", "work"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _get_user_storage_prefix(match: Match) -> str:
    return (match.owner_id or match.owner_username or "admin").strip().lower()


def _is_permanent_render_error(error_message: Optional[str]) -> bool:
    if not error_message:
        return False
    lowered = error_message.lower()
    permanent_markers = (
        "no events logged",
        "no highlighted clips",
        "missing raw video",
        "not found",
    )
    return any(marker in lowered for marker in permanent_markers)


def _remove_file_quietly(path: Optional[str]) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning(f"Failed to remove temp file {path}: {exc}")


def _remove_dir_quietly(path: Optional[str]) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            shutil.rmtree(path)
    except OSError as exc:
        logger.warning(f"Failed to remove temp directory {path}: {exc}")


def _matches_active_id(entry_name: str, active_ids: set[str]) -> bool:
    for active_id in active_ids:
        if not active_id:
            continue
        if active_id in entry_name:
            return True
    return False


def cleanup_abandoned_work_dirs(
    work_dir: str,
    job_repo: JobRepository,
    max_age_hours: float = 24.0,
) -> List[str]:
    """
    Removes abandoned scratch directories/files under renders/, post_upload/, and previews/
    older than max_age_hours, strictly preserving anything referenced by active queued/running jobs.
    """
    removed: List[str] = []
    if not work_dir or not os.path.isdir(work_dir):
        return removed

    cutoff = time.time() - (max_age_hours * 3600.0)
    active_jobs = job_repo.list_jobs(status="queued") + job_repo.list_jobs(status="running")
    active_match_ids = {str(j["match_id"]) for j in active_jobs if j.get("match_id")}
    active_render_ids = {str(j["render_id"]) for j in active_jobs if j.get("render_id")}
    protected_ids = active_match_ids | active_render_ids

    for subdir in ("renders", "post_upload", "previews"):
        target_root = os.path.join(work_dir, subdir)
        if not os.path.isdir(target_root):
            continue
        try:
            entries = os.listdir(target_root)
        except OSError as exc:
            logger.warning(f"Failed to list worker scratch directory {target_root}: {exc}")
            continue

        for name in entries:
            if _matches_active_id(name, protected_ids):
                continue
            full_path = os.path.join(target_root, name)
            try:
                mtime = os.path.getmtime(full_path)
            except OSError:
                continue
            if mtime >= cutoff:
                continue

            try:
                if os.path.isdir(full_path):
                    shutil.rmtree(full_path)
                else:
                    os.remove(full_path)
                removed.append(full_path)
            except OSError as exc:
                logger.warning(f"Failed to delete abandoned work path {full_path}: {exc}")

    return removed


class WorkerRunner:
    """
    Dedicated background worker process executing durable jobs in priority order:
    render (1) > post_upload (2) > preview (3).

    Supports graceful SIGTERM/SIGINT draining without burning retry attempts,
    heartbeat lease renewal with split-brain abort on lease loss, periodic stale
    lease reclamation, higher-priority preemption, and atomic checkpointed execution.
    """

    def __init__(
        self,
        db_repo: DatabaseRepository,
        storage_provider: StorageProvider,
        job_repo: JobRepository,
        worker_id: Optional[str] = None,
        work_dir: Optional[str] = None,
        lease_seconds: int = 90,
        heartbeat_interval: float = 15.0,
        reclaim_interval: float = 30.0,
        monitor_interval: float = 2.0,
        idle_poll_interval: float = 2.0,
        cleanup_interval: float = 3600.0,
    ):
        self.db_repo = db_repo
        self.storage_provider = storage_provider
        self.job_repo = job_repo
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{shortuuid.uuid()[:6]}"
        self.work_dir = work_dir or get_work_dir()
        self.lease_seconds = lease_seconds
        self.heartbeat_interval = heartbeat_interval
        self.reclaim_interval = reclaim_interval
        self.monitor_interval = monitor_interval
        self.idle_poll_interval = idle_poll_interval
        self.cleanup_interval = cleanup_interval

        self._shutdown_requested = False
        self._last_reclaim_ts = 0.0
        self._last_cleanup_ts = 0.0

    def install_signal_handlers(self) -> None:
        """Installs SIGTERM and SIGINT handlers to trigger graceful job pausing/drain."""
        def _handle_signal(signum, _frame):
            logger.info(f"Worker {self.worker_id} received signal {signum}; requesting graceful shutdown.")
            self._shutdown_requested = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                logger.debug(f"Could not register signal handler for {sig} outside main thread.")

    def _is_s3(self) -> bool:
        return bool(getattr(self.storage_provider, "bucket_name", None)) or os.getenv("STORAGE_TYPE", "").lower() == "s3"

    def _update_post_processing(self, match_id: str, status: Optional[str], stage: Optional[str]) -> None:
        try:
            self.db_repo.update_match_fields(
                match_id,
                {
                    "post_processing_status": status,
                    "post_processing_stage": stage,
                },
            )
        except Exception as exc:
            logger.warning(f"Failed updating post_processing state for match {match_id}: {exc}")

    def _start_heartbeat(
        self,
        job_id: str,
        on_lease_lost: Optional[Callable[[], None]] = None,
    ) -> Tuple[threading.Event, threading.Thread]:
        stop_event = threading.Event()

        def _beat():
            while not stop_event.wait(self.heartbeat_interval):
                try:
                    ok = self.job_repo.heartbeat_job(
                        job_id,
                        self.worker_id,
                        lease_seconds=self.lease_seconds,
                    )
                    if not ok:
                        logger.warning(f"Heartbeat lost lease for job {job_id} on worker {self.worker_id}; aborting.")
                        if callable(on_lease_lost):
                            on_lease_lost()
                        return
                except Exception as exc:
                    logger.warning(f"Heartbeat error for job {job_id}: {exc}")

        thread = threading.Thread(target=_beat, daemon=True, name=f"hb-{job_id[:8]}")
        thread.start()
        return stop_event, thread

    def _start_job_monitor(
        self,
        job_id: str,
        priority: int,
        check_higher_priority: bool,
        cancel_event: threading.Event,
        poll_interval: Optional[float] = None,
        state: Optional[dict] = None,
        set_cancel_event_on_pause: bool = True,
    ) -> Tuple[threading.Event, threading.Thread, dict]:
        stop_event = threading.Event()
        mon_state = state if state is not None else {"reason": None}
        interval = self.monitor_interval if poll_interval is None else poll_interval

        def _check_once() -> bool:
            if mon_state.get("reason") == "lease_lost":
                if set_cancel_event_on_pause:
                    cancel_event.set()
                return True
            if self._shutdown_requested:
                mon_state["reason"] = "paused"
                if set_cancel_event_on_pause:
                    cancel_event.set()
                return True
            try:
                if self.job_repo.is_cancel_requested(job_id):
                    mon_state["reason"] = "cancelled"
                    cancel_event.set()
                    return True
                if check_higher_priority and self.job_repo.has_queued_higher_priority(priority):
                    mon_state["reason"] = "paused"
                    if set_cancel_event_on_pause:
                        cancel_event.set()
                    return True
            except Exception as exc:
                logger.warning(f"Monitor check error for job {job_id}: {exc}")
            return False

        def _monitor():
            if _check_once():
                return
            while not stop_event.wait(interval):
                if _check_once():
                    return

        thread = threading.Thread(target=_monitor, daemon=True, name=f"mon-{job_id[:8]}")
        thread.start()
        return stop_event, thread, mon_state

    def _check_interrupt_sync(
        self,
        job_id: str,
        priority: int,
        check_higher_priority: bool,
        state: dict,
        cancel_event: threading.Event,
    ) -> Optional[str]:
        if state.get("reason"):
            if state["reason"] == "cancelled" or state["reason"] in ("paused", "lease_lost"):
                cancel_event.set()
            return state["reason"]
        if self._shutdown_requested:
            state["reason"] = "paused"
            cancel_event.set()
            return "paused"
        if self.job_repo.is_cancel_requested(job_id):
            state["reason"] = "cancelled"
            cancel_event.set()
            return "cancelled"
        if check_higher_priority and self.job_repo.has_queued_higher_priority(priority):
            state["reason"] = "paused"
            cancel_event.set()
            return "paused"
        return None

    def reclaim_stale(self) -> list[dict]:
        """Reclaims expired worker leases and syncs permanently failed/requeued renders in DB."""
        reclaimed = self.job_repo.reclaim_stale_jobs(stale_after_seconds=self.lease_seconds)
        now_iso = _utc_now_iso()
        for job in reclaimed:
            action = job.get("reclaimed_action")
            job_type = job.get("type")
            match_id = job.get("match_id")
            render_id = job.get("render_id")
            err_msg = job.get("error") or "Worker lease expired."

            if job_type == "render" and match_id and render_id:
                try:
                    if action == "failed":
                        update_render_job_status(
                            match_id,
                            render_id,
                            self.db_repo,
                            status="failed",
                            progress=0,
                            stage="Failed",
                            error=err_msg,
                            completed_at=now_iso,
                        )
                    elif action == "cancelled":
                        update_render_job_status(
                            match_id,
                            render_id,
                            self.db_repo,
                            status="failed",
                            progress=0,
                            stage="Cancelled",
                            error="Render job cancelled by user.",
                            completed_at=now_iso,
                        )
                    elif action == "requeued":
                        record = self.db_repo.get_match(match_id)
                        progress = 0
                        if record:
                            for r in record.get("renders") or []:
                                if r.get("id") == render_id:
                                    progress = int(r.get("progress") or 0)
                                    break
                        update_render_job_status(
                            match_id,
                            render_id,
                            self.db_repo,
                            status="pending",
                            progress=progress,
                            stage="Requeued after worker interruption",
                        )
                except Exception as exc:
                    logger.warning(f"Failed syncing reclaimed render {render_id}: {exc}")

            elif job_type in ("post_upload", "preview") and match_id:
                if action == "failed":
                    self._update_post_processing(match_id, "failed", err_msg)
                elif action == "cancelled":
                    self._update_post_processing(match_id, "failed", "Cancelled")
                elif action == "requeued":
                    self._update_post_processing(match_id, "queued", "Requeued after worker interruption")

        return reclaimed

    def handle_render_job(self, job: dict, mon_state: Optional[dict] = None) -> str:
        job_id = job["job_id"]
        match_id = job["match_id"]
        render_id = job.get("render_id") or (job.get("payload") or {}).get("render_id")
        if not render_id:
            self.job_repo.fail_job(job_id, "Missing render_id on render job.", worker_id=self.worker_id)
            return "failed"

        # Fail immediately without retrying if match or render job no longer exists
        record = self.db_repo.get_match(match_id)
        if not record or not any(r.get("id") == render_id for r in (record.get("renders") or [])):
            self.job_repo.fail_job(
                job_id,
                f"RenderJob {render_id} or match {match_id} not found.",
                worker_id=self.worker_id,
            )
            return "failed"

        attempts = int(job.get("attempts", 0))
        max_attempts = int(job.get("max_attempts", 3))
        is_final_attempt = (attempts + 1) >= max_attempts
        renders_work_dir = os.path.join(self.work_dir, "renders")
        render_temp_dir = os.path.join(renders_work_dir, f"{match_id}_{render_id}")

        cancel_event = threading.Event()
        shared_state = mon_state if mon_state is not None else {"reason": None}
        mon_stop, mon_thread, shared_state = self._start_job_monitor(
            job_id=job_id,
            priority=int(job.get("priority", 1)),
            check_higher_priority=False,
            cancel_event=cancel_event,
            poll_interval=min(1.0, self.monitor_interval),
            state=shared_state,
            set_cancel_event_on_pause=False,
        )
        try:
            result = execute_render_job(
                match_id,
                render_id,
                self.db_repo,
                self.storage_provider,
                should_cancel_fn=lambda: shared_state.get("reason") == "cancelled",
                should_pause_fn=lambda: self._shutdown_requested or shared_state.get("reason") == "paused",
                should_abort_fn=lambda: shared_state.get("reason") == "lease_lost",
                work_dir=renders_work_dir,
                job_id=job_id,
                cleanup_on_failure=is_final_attempt,
            )
        finally:
            mon_stop.set()
            mon_thread.join(timeout=2.0)

        if result == "lease_lost" or shared_state.get("reason") == "lease_lost":
            logger.warning(f"Render job {job_id} aborted due to lease loss; skipping DB/file mutation.")
            return "lease_lost"

        if result == "paused":
            self.job_repo.release_job(job_id, self.worker_id, error=None, increment_attempts=False)
            latest = self.job_repo.get_job(job_id)
            if latest and latest.get("status") == "cancelled":
                update_render_job_status(
                    match_id,
                    render_id,
                    self.db_repo,
                    status="failed",
                    progress=0,
                    stage="Cancelled",
                    error="Render job cancelled by user.",
                    completed_at=_utc_now_iso(),
                )
                return "cancelled"
            return "paused"

        if result == "cancelled":
            self.job_repo.fail_job(
                job_id,
                "Render job cancelled by user.",
                worker_id=self.worker_id,
                cancelled=True,
            )
            return "cancelled"

        if result == "completed":
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        # Failed path: inspect recorded error to decide immediate fail vs retry
        err_msg = "Render failed."
        current_progress = 0
        record = self.db_repo.get_match(match_id)
        if record:
            for r in record.get("renders") or []:
                if r.get("id") == render_id:
                    err_msg = r.get("error") or err_msg
                    current_progress = int(r.get("progress") or 0)
                    break

        if _is_permanent_render_error(err_msg) or is_final_attempt:
            _remove_dir_quietly(render_temp_dir)
            self.job_repo.fail_job(job_id, err_msg, worker_id=self.worker_id)
            return "failed"

        self.job_repo.release_job(job_id, self.worker_id, error=err_msg, increment_attempts=True)
        latest = self.job_repo.get_job(job_id)
        if latest and latest.get("status") == "cancelled":
            _remove_dir_quietly(render_temp_dir)
            update_render_job_status(
                match_id,
                render_id,
                self.db_repo,
                status="failed",
                progress=0,
                stage="Cancelled",
                error="Render job cancelled by user.",
                completed_at=_utc_now_iso(),
            )
            return "cancelled"

        update_render_job_status(
            match_id,
            render_id,
            self.db_repo,
            status="pending",
            progress=current_progress,
            stage=f"Retrying render (attempt {attempts + 2}/{max_attempts})",
            error=err_msg,
        )
        return "requeued"

    def _finish_interrupted_non_render(self, job_id: str, match_id: str, reason: str) -> str:
        if reason == "lease_lost":
            logger.warning(f"Job {job_id} aborted due to lease loss; skipping DB/job mutation.")
            return "lease_lost"
        if reason == "cancelled":
            self._update_post_processing(match_id, "failed", "Cancelled")
            self.job_repo.fail_job(job_id, "Cancelled by user.", worker_id=self.worker_id, cancelled=True)
            return "cancelled"
        self.job_repo.release_job(job_id, self.worker_id, error=None, increment_attempts=False)
        latest = self.job_repo.get_job(job_id)
        if latest and latest.get("status") == "cancelled":
            self._update_post_processing(match_id, "failed", "Cancelled")
            return "cancelled"
        self._update_post_processing(match_id, "queued", "Paused (will resume automatically)")
        return "paused"

    def handle_post_upload_job(
        self,
        job: dict,
        mon_state: Optional[dict] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        job_id = job["job_id"]
        match_id = job["match_id"]
        priority = int(job.get("priority", 2))
        payload = job.get("payload") or {}
        attempts = int(job.get("attempts", 0))
        max_attempts = int(job.get("max_attempts", 3))

        record = self.db_repo.get_match(match_id)
        if not record:
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        match = Match.model_validate(record)
        if not match.video_filename:
            self._update_post_processing(match_id, "completed", "Complete")
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        remote_path = payload.get("remote_path") or f"uploads/{match.video_filename}"
        local_hint = payload.get("local_file_path")
        is_s3 = self._is_s3()

        ev = cancel_event if cancel_event is not None else threading.Event()
        shared_state = mon_state if mon_state is not None else {"reason": None}
        mon_stop, mon_thread, shared_state = self._start_job_monitor(
            job_id=job_id,
            priority=priority,
            check_higher_priority=True,
            cancel_event=ev,
            state=shared_state,
            set_cancel_event_on_pause=True,
        )

        local_work_file: Optional[str] = None
        local_part_file: Optional[str] = None
        downloaded_from_s3 = False
        uploaded_optimized = False

        try:
            self._update_post_processing(match_id, "processing", "Checking video format")
            reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
            if reason:
                return self._finish_interrupted_non_render(job_id, match_id, reason)

            local_video_path = None
            source_to_check = None
            if is_s3:
                source_to_check = self.storage_provider.get_download_url(remote_path, expiration=7200)
            else:
                local_video_path = local_hint if (local_hint and os.path.exists(local_hint)) else self.storage_provider.get_local_path(remote_path)
                source_to_check = local_video_path

            # Sub-step 1: Check MP4 moov/mdat order without downloading multi-GB S3 files
            faststart_ok = is_mp4_faststart(source_to_check) if source_to_check else None
            if faststart_ok is True:
                logger.info(f"Match {match_id} video is already faststart-optimized; skipping download/re-upload.")
            else:
                reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                if reason:
                    return self._finish_interrupted_non_render(job_id, match_id, reason)

                self._update_post_processing(match_id, "processing", "Optimizing video for streaming")
                if is_s3:
                    post_dir = os.path.join(self.work_dir, "post_upload")
                    os.makedirs(post_dir, exist_ok=True)
                    local_work_file = os.path.join(post_dir, f"{match_id}.mp4")
                    local_part_file = f"{local_work_file}.part"
                    _remove_file_quietly(local_part_file)

                    dl_ok = self.storage_provider.download_file(remote_path, local_part_file)
                    reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                    if reason:
                        return self._finish_interrupted_non_render(job_id, match_id, reason)
                    if not dl_ok or not os.path.exists(local_part_file) or os.path.getsize(local_part_file) <= 0:
                        raise RuntimeError(f"Failed to download S3 video for faststart optimization: {remote_path}")
                    os.replace(local_part_file, local_work_file)
                    downloaded_from_s3 = True

                    opt_ok = optimize_video_for_faststart(local_work_file, cancel_event=ev)
                    reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                    if reason:
                        return self._finish_interrupted_non_render(job_id, match_id, reason)
                    if opt_ok:
                        if not self.storage_provider.upload_file(local_work_file, remote_path):
                            raise RuntimeError(f"Failed to upload faststart-optimized video to S3: {remote_path}")
                        uploaded_optimized = True
                elif local_video_path and os.path.exists(local_video_path):
                    optimize_video_for_faststart(local_video_path, cancel_event=ev)
                    reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                    if reason:
                        return self._finish_interrupted_non_render(job_id, match_id, reason)

            # Sub-step 3: Extract metadata via ffprobe (from local file or S3 pre-signed URL)
            reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
            if reason:
                return self._finish_interrupted_non_render(job_id, match_id, reason)

            self._update_post_processing(match_id, "processing", "Extracting video metadata")
            if local_work_file and os.path.exists(local_work_file):
                probe_target = local_work_file
            elif local_video_path and os.path.exists(local_video_path):
                probe_target = local_video_path
            elif is_s3:
                if uploaded_optimized or not source_to_check:
                    probe_target = self.storage_provider.get_download_url(remote_path, expiration=7200)
                else:
                    probe_target = source_to_check
            else:
                probe_target = None

            height = match.height
            if probe_target:
                meta = extract_video_metadata(probe_target)
                if shared_state.get("reason") == "lease_lost":
                    return "lease_lost"
                if meta and any(meta.get(k) is not None for k in ("fps", "duration", "width", "height")):
                    self.db_repo.update_match_metadata(
                        match_id,
                        fps=meta.get("fps"),
                        duration=meta.get("duration"),
                        width=meta.get("width"),
                        height=meta.get("height"),
                    )
                    if meta.get("height") is not None:
                        height = meta.get("height")

            # Sub-step 4: Enqueue preview job if 720p or 480p preview is missing
            refreshed = self.db_repo.get_match(match_id) or record
            has_720 = bool(refreshed.get("preview_video_filename"))
            has_480 = bool(refreshed.get("preview_video_480p_filename"))
            if height is None:
                height = refreshed.get("height")

            needs_720 = (not has_720) and (not height or height > 720)
            needs_480 = (not has_480) and (not height or height > 480)

            if shared_state.get("reason") == "lease_lost":
                return "lease_lost"

            if needs_720 or needs_480:
                self.job_repo.enqueue_job(
                    job_type="preview",
                    match_id=match_id,
                    priority=3,
                    dedup_key=f"preview:{match_id}",
                    payload={"match_id": match_id},
                )
                self._update_post_processing(match_id, "queued", "Previews queued")
            else:
                self._update_post_processing(match_id, "completed", "Complete")

            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        except Exception as exc:
            if shared_state.get("reason") == "lease_lost":
                logger.warning(f"post_upload job {job_id} aborted due to lease loss during error handling.")
                return "lease_lost"
            err_msg = str(exc)
            logger.error(f"post_upload job {job_id} failed for match {match_id}: {err_msg}", exc_info=True)
            if (attempts + 1) >= max_attempts:
                self._update_post_processing(match_id, "failed", f"Failed: {err_msg}")
                self.job_repo.fail_job(job_id, err_msg, worker_id=self.worker_id)
                return "failed"
            self.job_repo.release_job(job_id, self.worker_id, error=err_msg, increment_attempts=True)
            latest = self.job_repo.get_job(job_id)
            if latest and latest.get("status") == "cancelled":
                self._update_post_processing(match_id, "failed", "Cancelled")
                return "cancelled"
            self._update_post_processing(match_id, "queued", "Retrying optimization")
            return "requeued"

        finally:
            mon_stop.set()
            mon_thread.join(timeout=2.0)
            if shared_state.get("reason") != "lease_lost" and (downloaded_from_s3 or local_part_file or local_work_file):
                _remove_file_quietly(local_part_file)
                _remove_file_quietly(local_work_file)
                if local_work_file:
                    _remove_file_quietly(f"{local_work_file}.faststart.mp4")

    def handle_preview_job(
        self,
        job: dict,
        mon_state: Optional[dict] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        job_id = job["job_id"]
        match_id = job["match_id"]
        priority = int(job.get("priority", 3))
        attempts = int(job.get("attempts", 0))
        max_attempts = int(job.get("max_attempts", 3))

        record = self.db_repo.get_match(match_id)
        if not record:
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        match = Match.model_validate(record)
        if not match.video_filename:
            self._update_post_processing(match_id, "completed", "Complete")
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        has_720 = bool(match.preview_video_filename)
        has_480 = bool(match.preview_video_480p_filename)
        src_height = match.height or 0
        if (has_720 and has_480) or (has_480 and 0 < src_height <= 720) or (0 < src_height <= 480):
            self._update_post_processing(match_id, "completed", "Complete")
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            return "completed"

        is_s3 = self._is_s3()
        remote_video = f"uploads/{match.video_filename}"
        user_prefix = _get_user_storage_prefix(match)
        previews_dir = os.path.join(self.work_dir, "previews")
        os.makedirs(previews_dir, exist_ok=True)

        final_720 = os.path.join(previews_dir, f"{match_id}_720p.mp4")
        part_720 = f"{final_720}.part"
        final_480 = os.path.join(previews_dir, f"{match_id}_480p.mp4")
        part_480 = f"{final_480}.part"

        ev = cancel_event if cancel_event is not None else threading.Event()
        shared_state = mon_state if mon_state is not None else {"reason": None}
        mon_stop, mon_thread, shared_state = self._start_job_monitor(
            job_id=job_id,
            priority=priority,
            check_higher_priority=True,
            cancel_event=ev,
            state=shared_state,
            set_cancel_event_on_pause=True,
        )

        outcome = "failed"
        preserve_final_720 = False

        try:
            video_input = (
                self.storage_provider.get_download_url(remote_video, expiration=7200)
                if is_s3
                else self.storage_provider.get_local_path(remote_video)
            )
            if not video_input:
                raise RuntimeError(f"Cannot resolve source video for match {match_id}")

            if src_height == 0:
                meta = extract_video_metadata(video_input)
                if shared_state.get("reason") == "lease_lost":
                    outcome = "lease_lost"
                    preserve_final_720 = True
                    return outcome
                extracted_height = meta.get("height")
                if meta and any(meta.get(k) is not None for k in ("fps", "duration", "width", "height")):
                    self.db_repo.update_match_metadata(
                        match_id,
                        fps=meta.get("fps"),
                        duration=meta.get("duration"),
                        width=meta.get("width"),
                        height=extracted_height,
                    )
                src_height = extracted_height or 1080

            # 720p preview (skip if already in DB or source height <= 720)
            if not has_720 and src_height > 720:
                reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                if reason:
                    preserve_final_720 = reason in ("paused", "lease_lost")
                    outcome = self._finish_interrupted_non_render(job_id, match_id, reason)
                    return outcome

                self._update_post_processing(match_id, "processing", "Generating 720p preview")
                _remove_file_quietly(part_720)

                if not (os.path.exists(final_720) and os.path.getsize(final_720) > 0):
                    ok_720 = generate_preview(
                        video_input,
                        part_720,
                        target_height=720,
                        cancel_event=ev,
                    )
                    reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                    if reason:
                        preserve_final_720 = reason in ("paused", "lease_lost")
                        outcome = self._finish_interrupted_non_render(job_id, match_id, reason)
                        return outcome
                    if not ok_720 or not os.path.exists(part_720) or os.path.getsize(part_720) <= 0:
                        raise RuntimeError(f"720p preview generation failed for match {match_id}")
                    os.replace(part_720, final_720)

                new_720_filename = f"{user_prefix}/{match_id}_720p.mp4"
                if not self.storage_provider.upload_file(final_720, f"previews/{new_720_filename}"):
                    raise RuntimeError(f"Failed to upload 720p preview for match {match_id}")
                self.db_repo.update_match_previews(match_id, preview_720=new_720_filename)
                has_720 = True

            # 480p preview (skip if already in DB or source height <= 480)
            if not has_480 and src_height > 480:
                reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                if reason:
                    preserve_final_720 = reason in ("paused", "lease_lost")
                    outcome = self._finish_interrupted_non_render(job_id, match_id, reason)
                    return outcome

                self._update_post_processing(match_id, "processing", "Generating 480p preview")
                _remove_file_quietly(part_480)

                if not (os.path.exists(final_480) and os.path.getsize(final_480) > 0):
                    input_for_480 = (
                        final_720 if (os.path.exists(final_720) and os.path.getsize(final_720) > 0) else video_input
                    )
                    ok_480 = generate_preview(
                        input_for_480,
                        part_480,
                        target_height=480,
                        cancel_event=ev,
                    )
                    reason = self._check_interrupt_sync(job_id, priority, True, shared_state, ev)
                    if reason:
                        preserve_final_720 = reason in ("paused", "lease_lost")
                        outcome = self._finish_interrupted_non_render(job_id, match_id, reason)
                        return outcome
                    if not ok_480 or not os.path.exists(part_480) or os.path.getsize(part_480) <= 0:
                        raise RuntimeError(f"480p preview generation failed for match {match_id}")
                    os.replace(part_480, final_480)

                new_480_filename = f"{user_prefix}/{match_id}_480p.mp4"
                if not self.storage_provider.upload_file(final_480, f"previews/{new_480_filename}"):
                    raise RuntimeError(f"Failed to upload 480p preview for match {match_id}")
                self.db_repo.update_match_previews(match_id, preview_480=new_480_filename)
                has_480 = True

            if shared_state.get("reason") == "lease_lost":
                preserve_final_720 = True
                outcome = "lease_lost"
                return outcome

            self._update_post_processing(match_id, "completed", "Complete")
            self.job_repo.complete_job(job_id, worker_id=self.worker_id)
            outcome = "completed"
            return outcome

        except Exception as exc:
            if shared_state.get("reason") == "lease_lost":
                preserve_final_720 = True
                outcome = "lease_lost"
                logger.warning(f"preview job {job_id} aborted due to lease loss during error handling.")
                return outcome
            err_msg = str(exc)
            logger.error(f"preview job {job_id} failed for match {match_id}: {err_msg}", exc_info=True)
            if (attempts + 1) >= max_attempts:
                self._update_post_processing(match_id, "failed", f"Failed: {err_msg}")
                self.job_repo.fail_job(job_id, err_msg, worker_id=self.worker_id)
                outcome = "failed"
                return outcome
            self.job_repo.release_job(job_id, self.worker_id, error=err_msg, increment_attempts=True)
            latest = self.job_repo.get_job(job_id)
            if latest and latest.get("status") == "cancelled":
                self._update_post_processing(match_id, "failed", "Cancelled")
                outcome = "cancelled"
                return outcome
            preserve_final_720 = True
            self._update_post_processing(match_id, "queued", "Retrying preview generation")
            outcome = "requeued"
            return outcome

        finally:
            mon_stop.set()
            mon_thread.join(timeout=2.0)
            if shared_state.get("reason") != "lease_lost":
                _remove_file_quietly(part_720)
                _remove_file_quietly(part_480)
                _remove_file_quietly(final_480)
                if not preserve_final_720:
                    _remove_file_quietly(final_720)

    def _execute_claimed_job(self, job: dict) -> str:
        job_id = job["job_id"]
        job_type = job.get("type")
        mon_state: dict = {"reason": None}
        cancel_event = threading.Event()

        def _on_lease_lost() -> None:
            mon_state["reason"] = "lease_lost"
            if job_type in ("post_upload", "preview"):
                cancel_event.set()

        hb_stop, hb_thread = self._start_heartbeat(job_id, on_lease_lost=_on_lease_lost)
        try:
            if job_type == "render":
                return self.handle_render_job(job, mon_state=mon_state)
            if job_type == "post_upload":
                return self.handle_post_upload_job(job, mon_state=mon_state, cancel_event=cancel_event)
            if job_type == "preview":
                return self.handle_preview_job(job, mon_state=mon_state, cancel_event=cancel_event)
            self.job_repo.fail_job(job_id, f"Unknown job type: {job_type}", worker_id=self.worker_id)
            return "failed"
        except Exception as exc:
            if mon_state.get("reason") == "lease_lost":
                logger.warning(f"Unhandled exception after lease loss for job {job_id}; skipping job mutation.")
                return "lease_lost"
            err_msg = str(exc)
            logger.error(f"Unhandled exception executing job {job_id} ({job_type}): {err_msg}", exc_info=True)
            attempts = int(job.get("attempts", 0))
            max_attempts = int(job.get("max_attempts", 3))
            if (attempts + 1) >= max_attempts:
                self.job_repo.fail_job(job_id, err_msg, worker_id=self.worker_id)
                return "failed"
            self.job_repo.release_job(job_id, self.worker_id, error=err_msg, increment_attempts=True)
            return "requeued"
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)

    def run_once(self) -> bool:
        """Claims and executes at most one highest-priority queued job. Returns True if a job ran."""
        if self._shutdown_requested:
            return False
        job = self.job_repo.claim_next_job(self.worker_id, lease_seconds=self.lease_seconds)
        if job is None:
            return False
        logger.info(
            f"Worker {self.worker_id} claimed job {job['job_id']} "
            f"(type={job['type']}, priority={job['priority']}, match_id={job['match_id']})"
        )
        self._execute_claimed_job(job)
        return True

    def run_forever(self) -> None:
        """Main worker loop with startup recovery, periodic stale lease reclamation, and graceful shutdown."""
        logger.info(f"Starting durable worker {self.worker_id} (work_dir={self.work_dir})")
        os.makedirs(self.work_dir, exist_ok=True)
        # Force startup reclamation and abandoned scratch cleanup regardless of system uptime
        self._last_reclaim_ts = time.monotonic() - self.reclaim_interval
        self._last_cleanup_ts = time.monotonic() - self.cleanup_interval

        while not self._shutdown_requested:
            now = time.monotonic()
            if (now - self._last_reclaim_ts) >= self.reclaim_interval:
                self._last_reclaim_ts = now
                try:
                    reclaimed = self.reclaim_stale()
                    if reclaimed:
                        logger.info(f"Reclaimed {len(reclaimed)} stale job(s).")
                except Exception as exc:
                    logger.warning(f"Stale lease reclaim error: {exc}")

            if (now - self._last_cleanup_ts) >= self.cleanup_interval:
                self._last_cleanup_ts = now
                try:
                    removed = cleanup_abandoned_work_dirs(self.work_dir, self.job_repo)
                    if removed:
                        logger.info(f"Cleaned up {len(removed)} abandoned work dir entry/entries.")
                except Exception as exc:
                    logger.warning(f"Abandoned work dir cleanup error: {exc}")

            try:
                did_work = self.run_once()
            except Exception as exc:
                logger.error(f"Worker loop iteration error: {exc}", exc_info=True)
                did_work = False

            if not did_work and not self._shutdown_requested:
                time.sleep(self.idle_poll_interval)

        logger.info(f"Worker {self.worker_id} exited cleanly.")


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    runner = WorkerRunner(
        db_repo=get_db_repository(),
        storage_provider=get_storage_provider(),
        job_repo=get_job_repository(),
    )
    runner.install_signal_handlers()
    runner.run_forever()


if __name__ == "__main__":
    main()
