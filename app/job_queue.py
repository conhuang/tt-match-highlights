import os
import threading
from typing import Callable, Optional, Set


def _parse_positive_int(env_var: str, default: int) -> int:
    raw = os.getenv(env_var)
    if raw is None:
        return default
    try:
        val = int(raw)
        return val if val >= 1 else default
    except ValueError:
        return default


def _parse_non_negative_int(env_var: str, default: int) -> int:
    raw = os.getenv(env_var)
    if raw is None:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


# Strictly bound heavy FFmpeg workloads on small instances (e.g., t4g.small 2 vCPU / 2 GB RAM)
MAX_CONCURRENT_RENDERS = _parse_positive_int("MAX_CONCURRENT_RENDERS", 1)
MAX_CONCURRENT_POST_UPLOAD = _parse_positive_int("MAX_CONCURRENT_POST_UPLOAD", 1)

render_semaphore = threading.Semaphore(MAX_CONCURRENT_RENDERS)
post_upload_semaphore = threading.Semaphore(MAX_CONCURRENT_POST_UPLOAD)

_active_renders_lock = threading.Lock()
_active_render_ids: Set[str] = set()


def get_ffmpeg_thread_count() -> int:
    """
    Returns the thread cap for CPU-bound FFmpeg encodes.
    Defaults to max(1, cpu_count - 1) so at least one vCPU remains available for FastAPI requests.
    Override with FFMPEG_THREADS env var.
    """
    env_threads = os.getenv("FFMPEG_THREADS")
    if env_threads is not None:
        try:
            parsed = int(env_threads)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    cpu_count = os.cpu_count() or 2
    return max(1, cpu_count - 1)


def get_ffmpeg_nice_preexec() -> Optional[Callable[[], None]]:
    """
    Returns a POSIX preexec_fn that lowers FFmpeg CPU priority via os.nice()
    so background encodes do not starve the web server container.
    Set FFMPEG_NICE=0 to disable.
    """
    if os.name != "posix":
        return None
    nice_level = _parse_non_negative_int("FFMPEG_NICE", 10)
    if nice_level <= 0:
        return None

    def _apply_nice() -> None:
        try:
            os.nice(nice_level)
        except OSError:
            pass

    return _apply_nice


def is_render_active() -> bool:
    """Returns True if any highlight/match render job currently holds an execution slot."""
    with _active_renders_lock:
        return len(_active_render_ids) > 0


def acquire_render_slot(
    render_id: str,
    is_cancelled_fn: Optional[Callable[[], bool]] = None,
    on_queued_fn: Optional[Callable[[], None]] = None,
    poll_interval: float = 0.25,
) -> bool:
    """
    Acquires a concurrency-limited render execution slot.
    If all slots are busy, invokes on_queued_fn once and waits until a slot opens or the job is cancelled.
    Returns True if the slot was acquired, False if cancelled while waiting.
    """
    if is_cancelled_fn and is_cancelled_fn():
        return False

    acquired = render_semaphore.acquire(blocking=False)
    if not acquired:
        if on_queued_fn:
            on_queued_fn()
        while not acquired:
            if is_cancelled_fn and is_cancelled_fn():
                return False
            acquired = render_semaphore.acquire(timeout=poll_interval)

    with _active_renders_lock:
        _active_render_ids.add(render_id)
    return True


def release_render_slot(render_id: str) -> None:
    """Releases a previously acquired render execution slot."""
    released = False
    with _active_renders_lock:
        if render_id in _active_render_ids:
            _active_render_ids.discard(render_id)
            released = True
    if released:
        render_semaphore.release()
