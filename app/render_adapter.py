import os
import sys
import shutil
import subprocess
import time
import json
import logging
import threading
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple, Callable

# Automatically resolve src/ directory for tt_video_editor package
src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from app.models import Match, RenderJob
from app.video_utils import extract_video_metadata
from tt_video_editor.color_utils import (
    HDR_TRANSFER_FUNCTIONS,
    NCLC_MATRIX_MAP,
    NCLC_PRIMARIES_MAP,
    NCLC_TRANSFER_MAP,
    SCALE_MATRIX_MAP,
    build_card_video_filter,
    build_h264_color_bsf,
    build_hdr_to_sdr_filter,
    build_overlay_video_filter,
    build_sdr_clip_video_filter,
    get_nclc_codes,
    get_scale_color_matrix,
    parse_stream_color_metadata,
    resolve_output_color_metadata,
)

logger = logging.getLogger(__name__)

renders_update_lock = threading.Lock()


def update_render_job_status(
    match_id: str,
    render_id: str,
    db_repo,
    status: str,
    progress: int,
    stage: str,
    error: Optional[str] = None,
    filename: Optional[str] = None,
    completed_at: Optional[str] = None,
    render_duration_seconds: Optional[float] = None,
    video_duration_seconds: Optional[float] = None
):
    """Helper function to update a specific render job inside a match's renders array."""
    with renders_update_lock:
        record = db_repo.get_match(match_id)
        if not record:
            return
        
        match = Match.model_validate(record)
        updated_renders = []
        for r in match.renders:
            if r.id == render_id:
                r.status = status
                r.progress = progress
                r.stage = stage
                r.error = error
                if filename:
                    r.filename = filename
                if completed_at:
                    r.completed_at = completed_at
                if render_duration_seconds is not None:
                    r.render_duration_seconds = render_duration_seconds
                if video_duration_seconds is not None:
                    r.video_duration_seconds = video_duration_seconds
            updated_renders.append(r.model_dump())
        
        db_repo.update_match_fields(match_id, {"renders": updated_renders})


CANCELLED_RENDER_JOBS = set()
RUNNING_PROCESSES: Dict[str, subprocess.Popen] = {}
ACTIVE_RENDER_JOBS = set()
_render_state_lock = threading.Lock()
_on_render_start_hooks: List[Callable[[], None]] = []
_on_renders_idle_hooks: List[Callable[[], None]] = []


def register_render_lifecycle_hooks(
    on_start: Optional[Callable[[], None]] = None,
    on_idle: Optional[Callable[[], None]] = None,
) -> None:
    """Registers callbacks invoked when a render job starts and when all active render jobs finish."""
    with _render_state_lock:
        if on_start is not None and on_start not in _on_render_start_hooks:
            _on_render_start_hooks.append(on_start)
        if on_idle is not None and on_idle not in _on_renders_idle_hooks:
            _on_renders_idle_hooks.append(on_idle)


def has_active_renders() -> bool:
    """Returns True if any render job or render subprocess is currently active."""
    from app.job_queue import is_render_active
    with _render_state_lock:
        return bool(ACTIVE_RENDER_JOBS or RUNNING_PROCESSES or is_render_active())


def cancel_render_job(match_id: str, render_id: str, db_repo) -> bool:
    """
    Cancels an active render job, terminating any running FFmpeg subprocess mid-render.
    """
    CANCELLED_RENDER_JOBS.add(render_id)
    
    # Immediately kill active process if running
    proc = RUNNING_PROCESSES.get(render_id)
    if proc and proc.poll() is None:
        try:
            proc.kill()
            logger.info(f"Terminated active FFmpeg process for render {render_id}")
        except Exception as e:
            logger.warning(f"Error killing process for render_id {render_id}: {e}")

    now_iso = datetime.utcnow().isoformat() + "Z"
    update_render_job_status(
        match_id, render_id, db_repo,
        status="failed", progress=0, stage="Cancelled",
        error="Render job cancelled by user.",
        completed_at=now_iso
    )
    return True


class RenderPausedError(Exception):
    """Raised when a render job is gracefully paused for restart/shutdown while keeping checkpoints."""


class RenderLeaseLostError(Exception):
    """Raised when a worker loses its lease so it stops immediately without mutating shared DB/files."""


def _is_render_aborted(should_abort_fn: Optional[Callable[[], bool]] = None) -> bool:
    return callable(should_abort_fn) and bool(should_abort_fn())


def _is_render_cancelled(render_id: str, should_cancel_fn: Optional[Callable[[], bool]] = None) -> bool:
    return (render_id in CANCELLED_RENDER_JOBS) or (callable(should_cancel_fn) and bool(should_cancel_fn()))


def _is_render_paused(should_pause_fn: Optional[Callable[[], bool]] = None) -> bool:
    return callable(should_pause_fn) and bool(should_pause_fn())


def _terminate_process_gracefully(proc: subprocess.Popen, render_id: str, reason: str) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception as e:
            logger.warning(f"Error killing process for render_id {render_id} ({reason}): {e}")


def run_cancellable_cmd(
    cmd: List[str],
    render_id: str,
    should_cancel_fn: Optional[Callable[[], bool]] = None,
    should_pause_fn: Optional[Callable[[], bool]] = None,
    should_abort_fn: Optional[Callable[[], bool]] = None,
):
    """Executes a subprocess command while polling for abort/cancel/pause signals every 0.5s and applying CPU nice."""
    if _is_render_aborted(should_abort_fn):
        raise RenderLeaseLostError("Worker lease lost.")
    if _is_render_cancelled(render_id, should_cancel_fn):
        raise InterruptedError("Render job cancelled by user.")
    if _is_render_paused(should_pause_fn):
        raise RenderPausedError("Render job paused for restart.")

    from app.job_queue import apply_process_nice

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    apply_process_nice(proc.pid)
    RUNNING_PROCESSES[render_id] = proc
    try:
        while True:
            if _is_render_aborted(should_abort_fn):
                _terminate_process_gracefully(proc, render_id, "lease_lost")
                raise RenderLeaseLostError("Worker lease lost.")
            if _is_render_cancelled(render_id, should_cancel_fn):
                _terminate_process_gracefully(proc, render_id, "cancelled")
                raise InterruptedError("Render job cancelled by user.")
            if _is_render_paused(should_pause_fn):
                _terminate_process_gracefully(proc, render_id, "paused")
                raise RenderPausedError("Render job paused for restart.")
            try:
                ret = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                continue

        if _is_render_aborted(should_abort_fn):
            raise RenderLeaseLostError("Worker lease lost.")
        if _is_render_cancelled(render_id, should_cancel_fn):
            raise InterruptedError("Render job cancelled by user.")
        if ret != 0:
            if _is_render_paused(should_pause_fn):
                raise RenderPausedError("Render job paused for restart.")
            raise RuntimeError(f"FFmpeg process returned non-zero exit code {ret}")
    finally:
        RUNNING_PROCESSES.pop(render_id, None)


def _get_s3_cache_thresholds() -> Tuple[int, int, int]:
    """Returns (min_clips, max_file_bytes, free_headroom_bytes) for adaptive local S3 source caching."""
    try:
        min_clips = max(1, int(os.getenv("RENDER_S3_CACHE_MIN_CLIPS", "15")))
    except ValueError:
        min_clips = 15
    try:
        max_bytes = max(1, int(os.getenv("RENDER_S3_CACHE_MAX_BYTES", str(1500 * 1024 * 1024))))
    except ValueError:
        max_bytes = 1500 * 1024 * 1024
    try:
        headroom = max(0, int(os.getenv("RENDER_S3_CACHE_FREE_HEADROOM_BYTES", str(512 * 1024 * 1024))))
    except ValueError:
        headroom = 512 * 1024 * 1024
    return min_clips, max_bytes, headroom


def should_cache_s3_source_locally(
    clip_count: int,
    object_size: Optional[int],
    cache_dir: str
) -> bool:
    """
    Decides whether a high-rally S3 render should download the source video once into temp_dir
    instead of performing repeated remote HTTP range seeks and TLS handshakes per clip.
    Safely guards small EC2 volumes by requiring ample free disk headroom.
    """
    min_clips, max_bytes, headroom = _get_s3_cache_thresholds()
    if clip_count < min_clips:
        return False
    if object_size is None or object_size <= 0 or object_size > max_bytes:
        return False
    try:
        os.makedirs(cache_dir, exist_ok=True)
        free_bytes = shutil.disk_usage(cache_dir).free
        required_bytes = int(object_size * 2.5) + headroom
        return free_bytes >= required_bytes
    except OSError:
        return False

def probe_video_stream_info(
    video_source_path: str,
    default_width: int = 1920,
    default_height: int = 1080,
    default_fps: Optional[float] = None
) -> Dict[str, Any]:
    """
    Probes video dimensions, exact rational FPS, color space metadata, and HDR status using ffprobe.
    Normalizes max resolution to 1080p.
    """
    orig_width = default_width
    orig_height = default_height
    output_fps = None
    color_space, color_trc, color_primaries = "bt709", "bt709", "bt709"
    is_hdr = False
    audio_map: Optional[str] = "0:a:0?"

    try:
        from app.video_utils import select_safe_audio_map

        cmd_fps = [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,codec_tag_string,r_frame_rate,width,height,color_space,color_transfer,color_primaries",
            "-of", "json", video_source_path
        ]
        res_fps = subprocess.run(cmd_fps, capture_output=True, text=True, timeout=60)
        data_fps = json.loads(res_fps.stdout)
        streams = data_fps.get("streams") or []
        video_st = None
        for s in streams:
            ctype = s.get("codec_type")
            if ctype == "video" or ctype is None:
                video_st = s
                break
        if video_st:
            if video_st.get("width") and video_st.get("height"):
                orig_width, orig_height = int(video_st["width"]), int(video_st["height"])
            if "r_frame_rate" in video_st:
                num, den = map(float, video_st["r_frame_rate"].split("/"))
                fps = num / den if den != 0 else 0
                if fps > 0:
                    output_fps = str(fps)
            color_meta = parse_stream_color_metadata(video_st)
            color_space = color_meta["color_space"]
            color_trc = color_meta["color_trc"]
            color_primaries = color_meta["color_primaries"]
            is_hdr = color_meta["is_hdr"]
        if any(s.get("codec_type") == "audio" for s in streams):
            audio_map = select_safe_audio_map(streams)
    except Exception as e:
        logger.warning(f"ffprobe stream inspection error: {e}")

    if not output_fps:
        output_fps = str(default_fps) if default_fps and default_fps > 0 else "30"

    # 1080p Max Resolution Normalization
    MAX_WIDTH = 1920
    MAX_HEIGHT = 1080
    if orig_width > MAX_WIDTH or orig_height > MAX_HEIGHT:
        scale_factor = min(MAX_WIDTH / orig_width, MAX_HEIGHT / orig_height)
        width = int(orig_width * scale_factor)
        height = int(orig_height * scale_factor)
        width = width - (width % 2)
        height = height - (height % 2)
    else:
        width, height = orig_width, orig_height

    return {
        "width": width,
        "height": height,
        "output_fps": output_fps,
        "color_space": color_space,
        "color_trc": color_trc,
        "color_primaries": color_primaries,
        "is_hdr": is_hdr,
        "audio_map": audio_map,
    }


def build_ffmpeg_card_cmd(
    card_path: str,
    duration: float,
    width: int,
    height: int,
    encoder: str,
    encoder_opts: List[str],
    color_primaries: str,
    color_trc: str,
    color_space: str,
    output_fps: str,
    output_path: str,
    is_hdr: bool = False,
) -> List[str]:
    """Constructs FFmpeg command list for rendering an inter-game title card segment with TV-range and SAR parity."""
    out_primaries, out_trc, out_space = resolve_output_color_metadata(
        color_primaries, color_trc, color_space, is_hdr=is_hdr
    )
    bsf_opt = build_h264_color_bsf(out_primaries, out_trc, out_space, full_range=False)
    vf = build_card_video_filter(width, height, out_space)
    return [
        "ffmpeg", "-y", "-loop", "1", "-i", card_path,
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-t", str(duration),
        "-vf", vf,
        "-c:v", encoder
    ] + encoder_opts + [
        "-bsf:v", bsf_opt,
        "-color_primaries", out_primaries,
        "-color_trc", out_trc,
        "-colorspace", out_space,
        "-color_range", "tv",
        "-pix_fmt", "yuv420p",
        "-r", output_fps,
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-shortest",
    ] + (["-f", "mp4"] if output_path.endswith(".part") else []) + [output_path]


def build_ffmpeg_clip_cmd(
    start_time: float,
    end_time: float,
    video_input_source: str,
    overlay_path: Optional[str],
    width: int,
    height: int,
    encoder: str,
    encoder_opts: List[str],
    color_primaries: str,
    color_trc: str,
    color_space: str,
    output_fps: str,
    output_path: str,
    is_hdr: bool = False,
    audio_map: Optional[str] = "0:a:0?",
) -> List[str]:
    """Constructs FFmpeg command list for rendering a rally video clip segment with optional HDR tone-mapping."""
    http_opts: List[str] = []
    if video_input_source.startswith(("http://", "https://")):
        # Reuse TCP/TLS connections across byte-range seeks and recover cleanly from transient disconnects
        http_opts = [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-multiple_requests", "1",
        ]

    out_primaries, out_trc, out_space = resolve_output_color_metadata(
        color_primaries, color_trc, color_space, is_hdr=is_hdr
    )

    if is_hdr:
        base_video_filter = build_hdr_to_sdr_filter(
            width=width,
            height=height,
            source_color_primaries=color_primaries,
            source_color_trc=color_trc,
            source_color_space=color_space,
        )
    else:
        base_video_filter = build_sdr_clip_video_filter(width, height)

    has_overlay = bool(overlay_path and os.path.exists(overlay_path))
    if has_overlay:
        overlay_filter = build_overlay_video_filter(out_space)
        filter_graph = (
            f"[0:v]{base_video_filter}[vscaled];"
            f"[1:v]{overlay_filter}[ov];"
            f"[vscaled][ov]overlay=0:0[outv]"
        )
        map_v = "[outv]"
        inputs = http_opts + ["-i", video_input_source, "-i", overlay_path]
        next_input_idx = 2
    else:
        filter_graph = f"[0:v]{base_video_filter}[vscaled]"
        map_v = "[vscaled]"
        inputs = http_opts + ["-i", video_input_source]
        next_input_idx = 1

    extra_output_flags: List[str] = []
    if audio_map:
        effective_audio_map = audio_map
    else:
        # Source has only unsupported audio (e.g. apac-only); synthesize silent stereo AAC for concat parity
        inputs = inputs + ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        effective_audio_map = f"{next_input_idx}:a:0"
        extra_output_flags.append("-shortest")

    bsf_opt = build_h264_color_bsf(out_primaries, out_trc, out_space, full_range=False)

    return [
        "ffmpeg", "-y",
        "-ss", str(start_time),
        "-to", str(end_time)
    ] + inputs + [
        "-filter_complex", filter_graph,
        "-map", map_v,
        "-map", effective_audio_map,
        "-c:v", encoder
    ] + encoder_opts + [
        "-bsf:v", bsf_opt,
        "-color_primaries", out_primaries,
        "-color_trc", out_trc,
        "-colorspace", out_space,
        "-color_range", "tv",
        "-pix_fmt", "yuv420p",
        "-r", output_fps,
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
    ] + extra_output_flags + (["-f", "mp4"] if output_path.endswith(".part") else []) + [
        output_path
    ]


def build_ffmpeg_concat_cmd(
    concat_list_path: str,
    output_path: str,
    color_primaries: str = "bt709",
    color_trc: str = "bt709",
    color_space: str = "bt709",
    is_hdr: bool = False,
) -> List[str]:
    """Constructs FFmpeg command list for concatenating rendered video segments with container-level NCLC color metadata."""
    out_primaries, out_trc, out_space = resolve_output_color_metadata(
        color_primaries, color_trc, color_space, is_hdr=is_hdr
    )
    bsf_opt = build_h264_color_bsf(out_primaries, out_trc, out_space, full_range=False)
    return [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_list_path,
        "-c", "copy",
        "-bsf:v", bsf_opt,
        "-color_primaries", out_primaries,
        "-color_trc", out_trc,
        "-colorspace", out_space,
        "-color_range", "tv",
        "-movflags", "+faststart",
    ] + (["-f", "mp4"] if output_path.endswith(".part") else []) + [output_path]


def _remove_file_if_exists(path: Optional[str]) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def execute_render_job(
    match_id: str,
    render_id: str,
    db_repo,
    storage_provider,
    should_cancel_fn: Optional[Callable[[], bool]] = None,
    should_pause_fn: Optional[Callable[[], bool]] = None,
    work_dir: Optional[str] = None,
    job_id: Optional[str] = None,
    cleanup_on_failure: bool = True,
    should_abort_fn: Optional[Callable[[], bool]] = None,
) -> str:
    """
    Background worker task executing video rendering for a match.
    Enforces concurrency limits via app.job_queue, CPU thread capping, 1080p max resolution capping,
    '-preset superfast', color space preservation/HDR tone-mapping, adaptive local S3 caching
    for high-rally matches when disk space permits, atomic .part segment checkpointing,
    and cooperative cancel/pause/lease-lost abort hooks.

    Returns one of: "completed", "paused", "cancelled", "failed", "lease_lost".
    """
    from app.job_queue import acquire_render_slot, release_render_slot, get_ffmpeg_thread_count

    render_start_time = time.time()
    record = db_repo.get_match(match_id)
    if not record:
        logger.error(f"Render failed: Match {match_id} not found.")
        return "failed"

    match = Match.model_validate(record)
    
    # Locate target render job configuration
    target_job: Optional[RenderJob] = None
    for r in match.renders:
        if r.id == render_id:
            target_job = r
            break

    if not target_job:
        logger.error(f"Render failed: RenderJob {render_id} not found in match {match_id}.")
        return "failed"

    current_progress = int(target_job.progress or 0)

    def _set_status(
        status: str,
        progress: int,
        stage: str,
        error: Optional[str] = None,
        filename: Optional[str] = None,
        completed_at: Optional[str] = None,
        render_duration_seconds: Optional[float] = None,
        video_duration_seconds: Optional[float] = None,
    ) -> None:
        nonlocal current_progress
        current_progress = progress
        update_render_job_status(
            match_id,
            render_id,
            db_repo,
            status=status,
            progress=progress,
            stage=stage,
            error=error,
            filename=filename,
            completed_at=completed_at,
            render_duration_seconds=render_duration_seconds,
            video_duration_seconds=video_duration_seconds,
        )

    def _check_control() -> None:
        if _is_render_aborted(should_abort_fn):
            raise RenderLeaseLostError("Worker lease lost.")
        if _is_render_cancelled(render_id, should_cancel_fn):
            raise InterruptedError("Render job cancelled by user.")
        if _is_render_paused(should_pause_fn):
            raise RenderPausedError("Render job paused for restart.")

    options = target_job.options
    highlights_only = options.highlights_only
    include_scoreboard = options.include_scoreboard
    include_game_cards = options.include_game_cards
    cpu_mode = options.cpu_mode

    events = match.events
    if not events:
        _set_status(
            status="failed", progress=0, stage="Failed",
            error="No events logged for this match."
        )
        return "failed"

    if highlights_only:
        events = [e for e in events if getattr(e, "isHighlight", False)]
        if not events:
            _set_status(
                status="failed", progress=0, stage="Failed",
                error="No highlighted clips found in this match."
            )
            return "failed"

    # Check input raw video file
    if not match.video_filename:
        _set_status(
            status="failed", progress=0, stage="Failed",
            error="Match missing raw video upload."
        )
        return "failed"

    # Check abort/cancel/pause before waiting for concurrency slot
    if _is_render_aborted(should_abort_fn):
        logger.warning(f"Render job {render_id} aborted before slot acquisition due to lease loss.")
        return "lease_lost"
    if _is_render_cancelled(render_id, should_cancel_fn):
        CANCELLED_RENDER_JOBS.discard(render_id)
        now_iso = datetime.utcnow().isoformat() + "Z"
        _set_status(
            status="failed", progress=0, stage="Cancelled",
            error="Render job cancelled by user.",
            completed_at=now_iso,
        )
        return "cancelled"
    if _is_render_paused(should_pause_fn):
        _set_status(
            status="pending", progress=current_progress,
            stage="Paused for restart (will resume automatically)",
        )
        return "paused"

    # Acquire global render concurrency slot so multiple renders serialize safely on t4g.small
    slot_acquired = acquire_render_slot(
        render_id=render_id,
        is_cancelled_fn=lambda: (
            _is_render_aborted(should_abort_fn)
            or _is_render_cancelled(render_id, should_cancel_fn)
            or _is_render_paused(should_pause_fn)
        ),
        on_queued_fn=lambda: _set_status(
            status="rendering", progress=current_progress,
            stage="Queued (waiting for active render to finish)"
        ),
    )
    if not slot_acquired:
        if _is_render_aborted(should_abort_fn):
            logger.warning(f"Render job {render_id} aborted while waiting for slot due to lease loss.")
            return "lease_lost"
        if _is_render_cancelled(render_id, should_cancel_fn):
            CANCELLED_RENDER_JOBS.discard(render_id)
            now_iso = datetime.utcnow().isoformat() + "Z"
            _set_status(
                status="failed", progress=0, stage="Cancelled",
                error="Render job cancelled by user.",
                completed_at=now_iso
            )
            return "cancelled"
        if _is_render_paused(should_pause_fn):
            _set_status(
                status="pending", progress=current_progress,
                stage="Paused for restart (will resume automatically)",
            )
            return "paused"
        CANCELLED_RENDER_JOBS.discard(render_id)
        now_iso = datetime.utcnow().isoformat() + "Z"
        _set_status(
            status="failed", progress=0, stage="Cancelled",
            error="Render job cancelled by user.",
            completed_at=now_iso
        )
        return "cancelled"

    # Mark render job active and preempt any running preview FFmpeg immediately
    with _render_state_lock:
        ACTIVE_RENDER_JOBS.add(render_id)
        start_hooks = list(_on_render_start_hooks)
    for hook in start_hooks:
        try:
            hook()
        except Exception as hook_err:
            logger.warning(f"Render start hook error: {hook_err}")

    local_base = getattr(storage_provider, "base_dir", "storage")
    if work_dir:
        temp_dir = os.path.join(work_dir, f"{match_id}_{render_id}")
    else:
        temp_dir = os.path.join(local_base, "temp_render_work", f"{match_id}_{render_id}")

    outcome = "failed"
    should_cleanup_temp_dir = True
    active_part_path: Optional[str] = None
    concat_part_path: Optional[str] = None

    try:
        # Re-check immediately after slot acquisition in case pause/cancel arrived concurrently
        _check_control()

        os.makedirs(temp_dir, exist_ok=True)
        _set_status(
            status="rendering", progress=max(current_progress, 5), stage="Preparing video source"
        )

        # Working Directory setup
        remote_video_key = f"uploads/{match.video_filename}"
        local_input_file = os.path.join(local_base, remote_video_key)
        is_s3 = bool(getattr(storage_provider, "bucket_name", None)) or os.getenv("STORAGE_TYPE") == "s3"

        # Determine input video source:
        # For high-rally S3 matches, cache source locally in temp_dir when disk headroom permits
        # to eliminate repeated remote HTTP range seeks & TLS handshakes per rally clip.
        video_input_source = None
        if is_s3:
            min_clips, _, _ = _get_s3_cache_thresholds()
            if len(events) >= min_clips:
                cached_source_path = os.path.join(temp_dir, f"source_{os.path.basename(match.video_filename)}")
                if os.path.exists(cached_source_path) and os.path.getsize(cached_source_path) > 0:
                    video_input_source = cached_source_path
                    logger.info(f"Reusing cached S3 source for resumed render {render_id}")
                else:
                    get_size = getattr(storage_provider, "get_object_size", None)
                    object_size = get_size(remote_video_key) if callable(get_size) else None
                    if should_cache_s3_source_locally(len(events), object_size, temp_dir):
                        cached_part = f"{cached_source_path}.part"
                        active_part_path = cached_part
                        _remove_file_if_exists(cached_part)
                        _set_status(
                            status="rendering", progress=max(current_progress, 5),
                            stage="Caching source video locally for fast multi-clip render"
                        )
                        if storage_provider.download_file(remote_video_key, cached_part) and os.path.exists(cached_part) and os.path.getsize(cached_part) > 0:
                            os.replace(cached_part, cached_source_path)
                            active_part_path = None
                            video_input_source = cached_source_path
                            logger.info(
                                f"Cached S3 source locally ({object_size} bytes) for {len(events)}-clip render {render_id}"
                            )
                        else:
                            _remove_file_if_exists(cached_part)
                            active_part_path = None

            if not video_input_source:
                video_input_source = storage_provider.get_download_url(remote_video_key, expiration=7200)
                if not video_input_source:
                    _set_status(
                        status="failed", progress=0, stage="Failed",
                        error="Failed to generate S3 streaming URL."
                    )
                    should_cleanup_temp_dir = cleanup_on_failure
                    outcome = "failed"
                    return outcome
                log_msg = f"INFO:     [S3 DIRECT RANGE STREAMING] URL generated for match {match_id}: {video_input_source[:80]}..."
                print(log_msg, flush=True)
                logger.info(log_msg)
                _set_status(
                    status="rendering", progress=max(current_progress, 5),
                    stage="Streaming clips directly from S3 (0s download wait)"
                )
        elif os.path.exists(local_input_file):
            video_input_source = local_input_file
            _set_status(
                status="rendering", progress=max(current_progress, 5),
                stage="Using local raw video source"
            )
        else:
            os.makedirs(os.path.dirname(local_input_file), exist_ok=True)
            download_success = storage_provider.download_file(remote_video_key, local_input_file)
            if not download_success or not os.path.exists(local_input_file):
                _set_status(
                    status="failed", progress=0, stage="Failed",
                    error="Failed to retrieve raw video file from storage."
                )
                should_cleanup_temp_dir = cleanup_on_failure
                outcome = "failed"
                return outcome
            video_input_source = local_input_file

        _check_control()

        # 1. Inspect Video Stream Information
        _set_status(
            status="rendering", progress=max(current_progress, 10), stage="Inspecting video metadata"
        )

        stream_info = probe_video_stream_info(
            video_input_source,
            default_width=match.width or 1920,
            default_height=match.height or 1080,
            default_fps=match.fps
        )
        width = stream_info["width"]
        height = stream_info["height"]
        output_fps = stream_info["output_fps"]
        color_space = stream_info["color_space"]
        color_trc = stream_info["color_trc"]
        color_primaries = stream_info["color_primaries"]
        is_hdr = bool(stream_info.get("is_hdr", False))
        audio_map = stream_info.get("audio_map", "0:a:0?")
        if is_hdr:
            logger.info(
                f"HDR source detected ({color_primaries}/{color_trc}/{color_space}) for match {match_id}; "
                "tone-mapping render output to BT.709 SDR."
            )

        # 2. Encoder Selection (-preset superfast + bounded threads for CPU / Linux)
        is_macos = sys.platform == "darwin"
        if cpu_mode or not is_macos:
            encoder = "libx264"
            encoder_opts = ["-preset", "superfast", "-crf", "18", "-threads", str(get_ffmpeg_thread_count())]
        else:
            encoder = "h264_videotoolbox"
            bitrate = "30M"
            encoder_opts = ["-b:v", bitrate]

        # 3. Prepare Scoreboard Generator & Segments
        _set_status(
            status="rendering", progress=max(current_progress, 15), stage="Generating scoreboard overlays"
        )

        from tt_video_editor import ScoreboardGenerator
        gen = ScoreboardGenerator(match.player1, match.player2, width=width, height=height)

        processed_segments = []
        p1_score, p2_score = 0, 0
        p1_sets, p2_sets = 0, 0
        game_num = 1
        p1_timeout_taken, p2_timeout_taken = False, False

        # Find first winner index for game 1 card
        first_winner_idx = -1
        for idx, e in enumerate(events):
            winner_val = getattr(e, "winner", None)
            if winner_val in [match.player1, match.player2]:
                first_winner_idx = idx
                break

        for i, event in enumerate(events):
            e_winner = getattr(event, "winner", None)
            e_start = getattr(event, "start", 0.0)
            e_end = getattr(event, "end", 0.0)
            e_timeout = getattr(event, "timeout_player", None)

            if not highlights_only and include_game_cards and i == first_winner_idx:
                game_card_path = os.path.join(temp_dir, "game_1.png")
                gen.create_game_card(1, game_card_path)
                processed_segments.append({
                    "type": "card",
                    "path": game_card_path,
                    "duration": 2.0,
                    "filename": "card_game_1.mp4"
                })

            overlay_path = os.path.join(temp_dir, f"score_{i}.png")
            if include_scoreboard:
                gen.create_scoreboard_image(
                    p1_score, p2_score, p1_sets, p2_sets,
                    overlay_path,
                    p1_timeout=p1_timeout_taken,
                    p2_timeout=p2_timeout_taken,
                    first_server=getattr(match, "first_server", "player1"),
                    artwork_style=getattr(options, "scoreboard_artwork", "classic"),
                    position=getattr(options, "scoreboard_position", "bottom-left"),
                    theme=getattr(options, "scoreboard_theme", "dark-blue"),
                    scale_factor=getattr(options, "scoreboard_scale", 1.0),
                    sets_color=getattr(options, "scoreboard_sets_color", "gold"),
                    border_style=getattr(options, "scoreboard_border_style", "rounded"),
                    font_style=getattr(options, "scoreboard_font_style", "modern"),
                    sets_bg=getattr(options, "scoreboard_sets_bg", "transparent")
                )

            use_overlay = (
                include_scoreboard and 
                (first_winner_idx != -1 and i >= first_winner_idx)
            )

            processed_segments.append({
                "type": "clip",
                "start": e_start,
                "end": e_end,
                "overlay": overlay_path if use_overlay else None,
                "filename": f"clip_event_{i}.mp4"
            })

            # Update scores
            if e_winner == match.player1:
                p1_score += 1
            elif e_winner == match.player2:
                p2_score += 1

            # Game transition
            if (p1_score >= 11 or p2_score >= 11) and abs(p1_score - p2_score) >= 2:
                if p1_score > p2_score:
                    p1_sets += 1
                else:
                    p2_sets += 1
                p1_score, p2_score = 0, 0
                game_num += 1

                if not highlights_only and include_game_cards and p1_sets < 3 and p2_sets < 3 and i < len(events) - 1:
                    card_path = os.path.join(temp_dir, f"game_{game_num}.png")
                    gen.create_game_card(game_num, card_path)
                    processed_segments.append({
                        "type": "card",
                        "path": card_path,
                        "duration": 2.0,
                        "filename": f"card_game_{game_num}.mp4"
                    })

            if e_timeout:
                if e_timeout == match.player1:
                    p1_timeout_taken = True
                else:
                    p2_timeout_taken = True

        # 4. Render Segments with Atomic .part Checkpointing
        total_segs = len(processed_segments)
        concat_list_path = os.path.join(temp_dir, "concat_list.txt")

        with open(concat_list_path, "w") as f_concat:
            for idx, seg in enumerate(processed_segments):
                _check_control()

                prog = 20 + int((idx / max(1, total_segs)) * 65)
                _set_status(
                    status="rendering", progress=prog,
                    stage=f"FFmpeg Encoding (Segment {idx + 1}/{total_segs})"
                )

                seg_output = os.path.join(temp_dir, seg["filename"])
                seg_part = f"{seg_output}.part"
                f_concat.write(f"file '{os.path.abspath(seg_output)}'\n")

                # Skip only atomically finalized non-empty segment files (never .part files)
                if os.path.exists(seg_output) and os.path.getsize(seg_output) > 0:
                    continue

                # Clean up any stale partial output from an interrupted attempt
                _remove_file_if_exists(seg_part)
                active_part_path = seg_part

                if seg["type"] == "card":
                    cmd = build_ffmpeg_card_cmd(
                        card_path=seg["path"],
                        duration=seg["duration"],
                        width=width,
                        height=height,
                        encoder=encoder,
                        encoder_opts=encoder_opts,
                        color_primaries=color_primaries,
                        color_trc=color_trc,
                        color_space=color_space,
                        output_fps=output_fps,
                        output_path=seg_part,
                        is_hdr=is_hdr,
                    )
                    run_cancellable_cmd(
                        cmd,
                        render_id,
                        should_cancel_fn=should_cancel_fn,
                        should_pause_fn=should_pause_fn,
                        should_abort_fn=should_abort_fn,
                    )

                elif seg["type"] == "clip":
                    seg_msg = f"INFO:     [FFMPEG S3 STREAMING] Segment {idx+1}/{total_segs} input: {video_input_source[:70]}..."
                    print(seg_msg, flush=True)
                    logger.info(seg_msg)
                    cmd = build_ffmpeg_clip_cmd(
                        start_time=seg["start"],
                        end_time=seg["end"],
                        video_input_source=video_input_source,
                        overlay_path=seg.get("overlay"),
                        width=width,
                        height=height,
                        encoder=encoder,
                        encoder_opts=encoder_opts,
                        color_primaries=color_primaries,
                        color_trc=color_trc,
                        color_space=color_space,
                        output_fps=output_fps,
                        output_path=seg_part,
                        is_hdr=is_hdr,
                        audio_map=audio_map,
                    )
                    run_cancellable_cmd(
                        cmd,
                        render_id,
                        should_cancel_fn=should_cancel_fn,
                        should_pause_fn=should_pause_fn,
                        should_abort_fn=should_abort_fn,
                    )

                if not os.path.exists(seg_part) or os.path.getsize(seg_part) <= 0:
                    raise RuntimeError(f"FFmpeg produced missing or empty segment file: {seg_part}")
                os.replace(seg_part, seg_output)
                active_part_path = None

        # 5. Concatenate Segments Atomically into Final MP4 Output
        _check_control()
        _set_status(
            status="rendering", progress=90, stage="Concatenating final output video"
        )

        user_prefix = (match.owner_id or match.owner_username or "admin").strip().lower()
        output_filename = f"{user_prefix}/{match_id}_{render_id}.mp4"
        local_output_path = os.path.join(local_base, "renders", output_filename)
        os.makedirs(os.path.dirname(local_output_path), exist_ok=True)
        concat_part_path = f"{local_output_path}.part"
        _remove_file_if_exists(concat_part_path)

        concat_cmd = build_ffmpeg_concat_cmd(
            concat_list_path,
            concat_part_path,
            color_primaries=color_primaries,
            color_trc=color_trc,
            color_space=color_space,
            is_hdr=is_hdr,
        )
        run_cancellable_cmd(
            concat_cmd,
            render_id,
            should_cancel_fn=should_cancel_fn,
            should_pause_fn=should_pause_fn,
            should_abort_fn=should_abort_fn,
        )
        if not os.path.exists(concat_part_path) or os.path.getsize(concat_part_path) <= 0:
            raise RuntimeError(f"FFmpeg concat produced missing or empty output file: {concat_part_path}")
        os.replace(concat_part_path, local_output_path)
        concat_part_path = None

        # 6. Upload to remote storage if S3 is active
        _check_control()
        remote_render_key = f"renders/{output_filename}"
        if getattr(storage_provider, "bucket_name", None):
            _set_status(
                status="rendering", progress=95, stage="Uploading rendered video to S3"
            )
            upload_ok = storage_provider.upload_file(local_output_path, remote_render_key)
            if upload_ok is False:
                raise RuntimeError(f"Failed to upload rendered video to S3: {remote_render_key}")

        # 7. Finalize Status
        completed_timestamp = datetime.utcnow().isoformat() + "Z"
        elapsed_sec = round(time.time() - render_start_time, 1)
        out_meta = extract_video_metadata(local_output_path)
        video_dur_sec = round(float(out_meta.get("duration") or 0.0), 1) if out_meta.get("duration") else None

        _set_status(
            status="completed", progress=100, stage="Complete",
            filename=output_filename, completed_at=completed_timestamp,
            render_duration_seconds=elapsed_sec,
            video_duration_seconds=video_dur_sec
        )
        logger.info(f"Render job {render_id} for match {match_id} completed successfully.")
        should_cleanup_temp_dir = True
        outcome = "completed"
        return outcome

    except RenderLeaseLostError:
        logger.warning(f"Render job {render_id} for match {match_id} aborted due to lease loss; leaving DB and temp_dir untouched.")
        should_cleanup_temp_dir = False
        outcome = "lease_lost"
        return outcome
    except RenderPausedError:
        logger.info(f"Render job {render_id} for match {match_id} paused gracefully at {current_progress}%.")
        should_cleanup_temp_dir = False
        _set_status(
            status="pending",
            progress=current_progress,
            stage="Paused for restart (will resume automatically)",
        )
        outcome = "paused"
        return outcome
    except InterruptedError:
        logger.info(f"Render job {render_id} for match {match_id} was cancelled by user.")
        should_cleanup_temp_dir = True
        now_iso = datetime.utcnow().isoformat() + "Z"
        _set_status(
            status="failed", progress=0, stage="Cancelled",
            error="Render job cancelled by user.",
            completed_at=now_iso
        )
        outcome = "cancelled"
        return outcome
    except Exception as e:
        logger.error(f"Render execution error for job {render_id}: {e}", exc_info=True)
        if _is_render_aborted(should_abort_fn):
            should_cleanup_temp_dir = False
            outcome = "lease_lost"
            return outcome
        should_cleanup_temp_dir = cleanup_on_failure
        _set_status(
            status="failed", progress=0, stage="Failed",
            error=str(e)
        )
        outcome = "failed"
        return outcome
    finally:
        if outcome != "lease_lost":
            _remove_file_if_exists(active_part_path)
            _remove_file_if_exists(concat_part_path)
        release_render_slot(render_id)
        CANCELLED_RENDER_JOBS.discard(render_id)
        RUNNING_PROCESSES.pop(render_id, None)
        if should_cleanup_temp_dir and outcome != "lease_lost" and temp_dir and os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except Exception:
                pass
            except OSError:
                pass
        with _render_state_lock:
            ACTIVE_RENDER_JOBS.discard(render_id)
            idle_hooks = (
                list(_on_renders_idle_hooks)
                if (not ACTIVE_RENDER_JOBS and not RUNNING_PROCESSES)
                else []
            )
        for hook in idle_hooks:
            try:
                hook()
            except Exception as hook_err:
                logger.warning(f"Render idle hook error: {hook_err}")
