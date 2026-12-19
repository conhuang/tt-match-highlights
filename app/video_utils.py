import os
import subprocess
import json
import logging
from typing import Dict, Any, Tuple, Optional

logger = logging.getLogger(__name__)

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


_UNSUPPORTED_AUDIO_CODECS = {"apac", "none", "unknown"}


def probe_media_streams(video_path: str) -> Dict[str, Any]:
    """
    Uses ffprobe to inspect video codec and choose a safe audio stream mapping.
    Skips unsupported audio tracks such as Apple Spatial Audio ('apac') when a
    standard decodable track (e.g. AAC/mp4a) is present.
    """
    result_info: Dict[str, Any] = {
        "video_codec": None,
        "audio_map": "0:a:0?",
        "has_audio": False,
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
        streams = data.get("streams", [])

        audio_streams = []
        for s in streams:
            ctype = s.get("codec_type")
            if ctype == "video" and result_info["video_codec"] is None:
                result_info["video_codec"] = (s.get("codec_name") or "").lower()
            elif ctype == "audio":
                audio_streams.append(s)

        if audio_streams:
            result_info["has_audio"] = True
            chosen_audio_pos = None
            for idx, s in enumerate(audio_streams):
                codec_name = (s.get("codec_name") or "").lower()
                codec_tag = (s.get("codec_tag_string") or "").lower()
                if codec_name not in _UNSUPPORTED_AUDIO_CODECS and codec_tag not in _UNSUPPORTED_AUDIO_CODECS:
                    chosen_audio_pos = idx
                    break
            if chosen_audio_pos is not None:
                result_info["audio_map"] = f"0:a:{chosen_audio_pos}?"
            else:
                # All audio tracks are unsupported (e.g. apac-only); omit audio so FFmpeg does not crash
                result_info["audio_map"] = None
    except Exception as e:
        logger.warning(f"ffprobe stream inspection failed for {video_path}: {e}")

    return result_info


def optimize_video_for_faststart(video_path: str, output_path: Optional[str] = None) -> bool:
    """
    Runs FFmpeg with -movflags +faststart -c copy to relocate the moov atom header
    to the beginning of the file for instant HTML5 web streaming.
    Only applies h264_metadata bitstream filtering when the source codec is H.264,
    and explicitly maps video + compatible audio streams to avoid failing on iPhone
    Spatial Audio (apac) or timed metadata (mebx) tracks.
    """
    if not os.path.exists(video_path):
        return False

    ext = os.path.splitext(video_path)[1].lower()
    out_ext = ext if ext in (".mp4", ".mov") else ".mp4"
    temp_output = output_path or f"{video_path}.faststart{out_ext}"

    stream_info = probe_media_streams(video_path)
    video_codec = stream_info.get("video_codec")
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

        cmd.extend(["-c", "copy"])

        # Only apply H.264 NCLC bitstream filter to H.264 streams (errors out on HEVC/hvc1)
        if video_codec == "h264":
            cmd.extend([
                "-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-colorspace", "bt709",
            ])

        cmd.extend([
            "-movflags", "+faststart",
            temp_output
        ])
        result = subprocess.run(cmd, capture_output=True, text=True)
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


def generate_preview(video_path: str, output_path: str, target_height: int = 720) -> bool:
    r"""
    Downscales a video to target_height (-vf scale=-2:min(target_height\,ih)) using fast
    browser-compatible 8-bit H.264 (yuv420p) + AAC encoding with +faststart for smooth
    HTML5 web playback, even from 10-bit HEVC HDR / Dolby Vision iPhone MOV sources.
    """
    is_url = video_path.startswith("http://") or video_path.startswith("https://")
    if not is_url and not os.path.exists(video_path):
        return False

    stream_info = probe_media_streams(video_path)
    audio_map = stream_info.get("audio_map")

    try:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        cmd = [
            "ffmpeg",
            "-y",
            "-i", video_path,
            "-map", "0:v:0",
        ]
        if audio_map:
            cmd.extend(["-map", audio_map])

        cmd.extend([
            "-vf", f"scale=-2:min({target_height}\\,ih),format=yuv420p",
            "-c:v", "libx264",
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-preset", "veryfast",
            "-crf", "22",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-colorspace", "bt709",
        ])

        if audio_map:
            cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"])
        else:
            cmd.append("-an")

        cmd.extend([
            "-movflags", "+faststart",
            output_path
        ])
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            logger.info(f"{target_height}p preview generation succeeded: {output_path}")
            return True
        else:
            logger.warning(f"{target_height}p preview generation failed: {result.stderr}")
            return False
    except Exception as e:
        logger.error(f"FFmpeg {target_height}p preview error: {e}")
        return False


def generate_720p_preview(video_path: str, output_path: str) -> bool:
    """Convenience helper to downscale a video to 720p."""
    return generate_preview(video_path, output_path, target_height=720)


def generate_480p_preview(video_path: str, output_path: str) -> bool:
    """Convenience helper to downscale a video to 480p for low-bandwidth editing."""
    return generate_preview(video_path, output_path, target_height=480)

