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
    resolve_output_color_metadata,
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
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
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
    Supports both local file paths and HTTP/HTTPS URLs (using fast range seeking).
    """
    is_url = video_path.startswith(("http://", "https://"))
    if not is_url and not os.path.exists(video_path):
        return False
        
    try:
        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        cmd = [
            "ffmpeg",
            "-y",
            "-ss", str(timestamp),
        ]
        if is_url:
            cmd.extend([
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ])
        cmd.extend([
            "-i", video_path,
            "-vframes", "1",
            "-q:v", "2",
            output_path,
        ])
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        return result.returncode == 0 and os.path.exists(output_path)
    except subprocess.TimeoutExpired:
        logger.warning(f"Thumbnail generation timed out after 30s at {timestamp}s for {video_path}")
        _cleanup_partial_output(output_path)
        return False
    except Exception as e:
        logger.error(f"Thumbnail generation error at {timestamp}s: {e}")
        return False


_UNSUPPORTED_AUDIO_CODECS = {"apac", "none", "unknown"}


def select_safe_audio_map(streams: list) -> Optional[str]:
    """
    Given ffprobe stream dicts, selects the first decodable audio track as '0:a:<idx>?'.
    Skips unsupported codecs such as Apple Spatial Audio ('apac') or unrecognized streams.
    Returns '0:a:0?' when no audio stream metadata is present (safe optional fallback),
    or None if audio tracks exist but every track is unsupported.
    """
    audio_streams = [s for s in (streams or []) if s.get("codec_type") == "audio"]
    if not audio_streams:
        return "0:a:0?"

    for idx, s in enumerate(audio_streams):
        codec_name = (s.get("codec_name") or "").strip().lower()
        codec_tag = (s.get("codec_tag_string") or "").strip().lower()
        if (
            codec_name
            and codec_name not in _UNSUPPORTED_AUDIO_CODECS
            and codec_tag not in _UNSUPPORTED_AUDIO_CODECS
        ):
            return f"0:a:{idx}?"
    return None


def _get_preview_ffmpeg_preset() -> str:
    """Returns FFmpeg x264 preset for preview transcoding (defaults to superfast for t4g.small)."""
    allowed = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium"}
    raw = (os.getenv("PREVIEW_FFMPEG_PRESET", "superfast") or "superfast").strip().lower()
    return raw if raw in allowed else "superfast"


def probe_media_streams(video_path: str) -> Dict[str, Any]:
    """
    Uses a single ffprobe call to inspect video codec, HDR/color metadata, and choose
    a safe audio stream mapping. Skips unsupported audio tracks such as Apple Spatial
    Audio ('apac') when a standard decodable track (e.g. AAC/mp4a) is present.
    """
    result_info: Dict[str, Any] = {
        "video_codec": None,
        "audio_map": "0:a:0?",
        "has_audio": False,
        "color_space": "bt709",
        "color_trc": "bt709",
        "color_primaries": "bt709",
        "is_hdr": False,
    }
    is_url = video_path.startswith("http://") or video_path.startswith("https://")
    if not is_url and not os.path.exists(video_path):
        return result_info

    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-show_streams",
            "-of", "json",
            video_path
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        streams = data.get("streams") or []

        video_found = False
        has_audio = False
        for s in streams:
            ctype = s.get("codec_type")
            if not video_found and (ctype == "video" or ctype is None):
                video_found = True
                if s.get("codec_name"):
                    result_info["video_codec"] = (s.get("codec_name") or "").lower()
                result_info.update(parse_stream_color_metadata(s))
            elif ctype == "audio":
                has_audio = True

        result_info["has_audio"] = has_audio
        if has_audio:
            result_info["audio_map"] = select_safe_audio_map(streams)
    except Exception as e:
        logger.warning(f"ffprobe stream inspection failed for {video_path}: {e}")

    return result_info


def optimize_video_for_faststart(video_path: str, output_path: Optional[str] = None) -> bool:
    """
    Runs FFmpeg with -movflags +faststart -c copy to relocate the moov atom header
    to the beginning of the file for instant HTML5 web streaming while preserving
    the original codec and color metadata (including HEVC / HDR / Dolby Vision uploads)
    and explicitly mapping video + compatible audio to avoid failing on Apple Spatial
    Audio (apac) or timed metadata (mebx) tracks.
    """
    if not os.path.exists(video_path):
        return False

    from app.job_queue import run_throttled_subprocess

    ext = os.path.splitext(video_path)[1].lower()
    out_ext = ext if ext in (".mp4", ".mov") else ".mp4"
    temp_output = output_path or f"{video_path}.faststart{out_ext}"

    stream_info = probe_media_streams(video_path)
    audio_map = stream_info.get("audio_map")

    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i", video_path,
            "-map", "0:v:0",
        ]
        if audio_map:
            cmd.extend(["-map", audio_map])

        cmd.extend([
            "-c", "copy",
            "-movflags", "+faststart",
            temp_output
        ])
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
    """Probes source color/HDR metadata and safe audio stream mapping for preview transcoding."""
    return probe_media_streams(video_path)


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
    and explicitly mapping compatible audio streams (skipping Apple Spatial Audio 'apac').
    """
    is_url = video_path.startswith("http://") or video_path.startswith("https://")
    if not is_url and not os.path.exists(video_path):
        return False

    if cancel_event is not None and cancel_event.is_set():
        logger.info(f"{target_height}p preview generation cancelled before start: {output_path}")
        return False

    threads = _get_preview_ffmpeg_threads()
    preset = _get_preview_ffmpeg_preset()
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
        audio_map = probe_info.get("audio_map")
        out_primaries, out_trc, out_space = resolve_output_color_metadata(
            probe_info["color_primaries"],
            probe_info["color_trc"],
            probe_info["color_space"],
            is_hdr=probe_info["is_hdr"],
        )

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

        bsf_opt = build_h264_color_bsf(out_primaries, out_trc, out_space, full_range=False)
        http_opts = [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-multiple_requests", "1",
        ] if is_url else []
        cmd = [
            "ffmpeg",
            "-y",
        ] + http_opts + [
            "-i", video_path,
            "-map", "0:v:0",
        ]
        if audio_map:
            cmd.extend(["-map", audio_map])

        cmd.extend([
            "-vf", vf,
            "-c:v", "libx264",
            "-profile:v", "high",
            "-preset", preset,
            "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-threads", threads,
            "-bsf:v", bsf_opt,
            "-color_primaries", out_primaries,
            "-color_trc", out_trc,
            "-colorspace", out_space,
            "-color_range", "tv",
        ])

        if audio_map:
            cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"])
        else:
            cmd.append("-an")

        cmd.extend([
            "-movflags", "+faststart",
            output_path
        ])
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

