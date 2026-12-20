import os
import sys
import subprocess
import json
import logging
import threading
from typing import Dict, Any, Tuple, Optional, Callable

src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from tt_video_editor.color_utils import (
    build_h264_color_bsf,
    build_hdr_to_sdr_filter,
    parse_stream_color_metadata,
)

logger = logging.getLogger(__name__)


def _get_preview_ffmpeg_threads() -> str:
    raw = os.getenv("PREVIEW_FFMPEG_THREADS", "1")
    try:
        threads = int(raw)
        if threads < 1:
            threads = 1
    except (TypeError, ValueError):
        threads = 1
    return str(threads)


def _lower_process_priority(pid: Optional[int] = None) -> bool:
    """
    Lowers CPU scheduling priority of a spawned preview FFmpeg process via os.setpriority()
    instead of subprocess preexec_fn, keeping posix_spawn enabled and avoiding
    fork-after-threads deadlocks inside multi-threaded FastAPI workers.
    """
    if os.name != "posix" or not hasattr(os, "setpriority") or not hasattr(os, "PRIO_PROCESS"):
        return False
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 19)
        return True
    except (OSError, PermissionError, ProcessLookupError):
        return False


def _cleanup_partial_output(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass

def extract_video_metadata(video_path: str) -> Dict[str, Any]:
    """
    Uses ffprobe to extract video properties (fps, duration, width, height).
    Returns a dictionary containing the extracted attributes.
    """
    is_url = video_path.startswith("http://") or video_path.startswith("https://")
    if not is_url and not os.path.exists(video_path):
        logger.error(f"Video file not found: {video_path}")
        return {"fps": None, "duration": None, "width": None, "height": None}

    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=r_frame_rate,duration,width,height,nb_frames",
            "-of", "json",
            video_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        
        if "streams" not in data or not data["streams"]:
            return {"fps": None, "duration": None, "width": None, "height": None}

        stream = data["streams"][0]
        
        # Calculate FPS
        num, den = map(float, stream.get("r_frame_rate", "30/1").split("/"))
        fps = num / den if den != 0 else 0.0

        # Calculate Duration
        duration = float(stream.get("duration", 0))
        if duration == 0 and "nb_frames" in stream and fps > 0:
            duration = round(int(stream["nb_frames"]) / fps, 2)

        width = stream.get("width")
        height = stream.get("height")

        return {
            "fps": fps,
            "duration": duration,
            "width": width,
            "height": height
        }
    except Exception as e:
        logger.warning(f"ffprobe metadata extraction failed for {video_path}: {e}")
        return {"fps": None, "duration": None, "width": None, "height": None}


def generate_frame_thumbnail(video_path: str, output_path: str, timestamp: float = 0.0) -> bool:
    """
    Extracts a JPEG frame snapshot at the specified timestamp using FFmpeg.
    """
    if not os.path.exists(video_path):
        return False
        
    try:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        cmd = [
            "ffmpeg",
            "-y",
            "-ss", str(timestamp),
            "-i", video_path,
            "-vframes", "1",
            "-q:v", "2",
            output_path
        ]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return result.returncode == 0 and os.path.exists(output_path)
    except Exception as e:
        logger.error(f"Thumbnail generation error at {timestamp}s: {e}")
        return False


def optimize_video_for_faststart(video_path: str, output_path: Optional[str] = None) -> bool:
    """
    Runs FFmpeg with -movflags +faststart -c copy to relocate the moov atom header
    to the beginning of the file for instant HTML5 web streaming while preserving
    the original codec and color metadata (including HEVC / HDR / Dolby Vision uploads).
    """
    if not os.path.exists(video_path):
        return False

    from app.job_queue import run_throttled_subprocess

    temp_output = output_path or f"{video_path}.faststart.mp4"
    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i", video_path,
            "-c", "copy",
            "-movflags", "+faststart",
            temp_output
        ]
        result = run_throttled_subprocess(cmd, capture_output=True, text=True)
        if result.returncode == 0 and os.path.exists(temp_output) and os.path.getsize(temp_output) > 0:
            if output_path is None:
                os.replace(temp_output, video_path)
            logger.info(f"Faststart optimization succeeded for {video_path}")
            return True
        else:
            logger.warning(f"Faststart optimization failed for {video_path}: {result.stderr}")
            if output_path is None and os.path.exists(temp_output):
                try:
                    os.remove(temp_output)
                except OSError:
                    pass
            return False
    except Exception as e:
        logger.error(f"FFmpeg faststart error for {video_path}: {e}")
        if output_path is None and os.path.exists(temp_output):
            try:
                os.remove(temp_output)
            except OSError:
                pass
        return False


def _probe_preview_stream_info(video_path: str) -> Dict[str, Any]:
    """Probes source color/HDR metadata for preview transcoding."""
    info: Dict[str, Any] = {
        "color_space": "bt709",
        "color_trc": "bt709",
        "color_primaries": "bt709",
        "is_hdr": False,
    }
    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=color_space,color_transfer,color_primaries",
            "-of", "json",
            video_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        data = json.loads(result.stdout)
        streams = data.get("streams") or []
        if streams:
            info.update(parse_stream_color_metadata(streams[0]))
    except Exception as e:
        logger.warning(f"Preview stream probe error for {video_path}: {e}")
    return info


def generate_preview(
    video_path: str,
    output_path: str,
    target_height: int = 720,
    cancel_event: Optional[threading.Event] = None,
    active_process_hook: Optional[Callable[[Optional[subprocess.Popen]], None]] = None,
) -> bool:
    r"""
    Downscales a video to target_height using 8-bit yuv420p H.264 with +faststart
    for universal HTML5 web playback, tone-mapping HDR / BT.2020 sources to BT.709 SDR
    so editor previews match rendered output lighting.
    """
    is_url = video_path.startswith("http://") or video_path.startswith("https://")
    if not is_url and not os.path.exists(video_path):
        return False

    if cancel_event is not None and cancel_event.is_set():
        logger.info(f"{target_height}p preview generation cancelled before start: {output_path}")
        return False

    threads = _get_preview_ffmpeg_threads()
    proc: Optional[subprocess.Popen] = None
    stderr_thread: Optional[threading.Thread] = None
    stderr_chunks = []
    stderr_chars = 0
    max_stderr_chars = 65536
    cancelled = False

    def _drain_stderr(stream) -> None:
        nonlocal stderr_chars
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk or not isinstance(chunk, str):
                    break
                if stderr_chars < max_stderr_chars:
                    stderr_chunks.append(chunk)
                    stderr_chars += len(chunk)
                else:
                    stderr_chunks.append(chunk)
                    if len(stderr_chunks) > 32:
                        del stderr_chunks[:16]
        except Exception:
            pass

    try:
        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        probe_info = _probe_preview_stream_info(video_path)
        if probe_info["is_hdr"]:
            vf = build_hdr_to_sdr_filter(
                width=-2,
                height=f"'min({target_height},ih)'",
                source_color_primaries=probe_info["color_primaries"],
                source_color_trc=probe_info["color_trc"],
                source_color_space=probe_info["color_space"],
            )
        else:
            vf = f"scale=-2:min({target_height}\\,ih):out_range=tv,format=yuv420p"

        bsf_opt = build_h264_color_bsf("bt709", "bt709", "bt709", full_range=False)
        cmd = [
            "ffmpeg",
            "-y",
            "-i", video_path,
            "-vf", vf,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-threads", threads,
            "-bsf:v", bsf_opt,
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-colorspace", "bt709",
            "-color_range", "tv",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            output_path
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        _lower_process_priority(getattr(proc, "pid", None))
        if active_process_hook is not None:
            active_process_hook(proc)

        if proc.stderr is not None:
            stderr_thread = threading.Thread(
                target=_drain_stderr,
                args=(proc.stderr,),
                daemon=True,
            )
            stderr_thread.start()

        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                logger.info(f"Cancelling {target_height}p preview generation: {output_path}")
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                break

            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue

        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            _cleanup_partial_output(output_path)
            return False

        if proc.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            logger.info(f"{target_height}p preview generation succeeded: {output_path}")
            return True
        else:
            logger.warning(f"{target_height}p preview generation failed: {''.join(stderr_chunks)}")
            _cleanup_partial_output(output_path)
            return False
    except Exception as e:
        logger.error(f"FFmpeg {target_height}p preview error: {e}")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        _cleanup_partial_output(output_path)
        return False
    finally:
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        if active_process_hook is not None:
            active_process_hook(None)


def generate_720p_preview(
    video_path: str,
    output_path: str,
    cancel_event: Optional[threading.Event] = None,
    active_process_hook: Optional[Callable[[Optional[subprocess.Popen]], None]] = None,
) -> bool:
    """Convenience helper to downscale a video to 720p."""
    return generate_preview(
        video_path,
        output_path,
        target_height=720,
        cancel_event=cancel_event,
        active_process_hook=active_process_hook,
    )


def generate_480p_preview(
    video_path: str,
    output_path: str,
    cancel_event: Optional[threading.Event] = None,
    active_process_hook: Optional[Callable[[Optional[subprocess.Popen]], None]] = None,
) -> bool:
    """Convenience helper to downscale a video to 480p for low-bandwidth editing."""
    return generate_preview(
        video_path,
        output_path,
        target_height=480,
        cancel_event=cancel_event,
        active_process_hook=active_process_hook,
    )

