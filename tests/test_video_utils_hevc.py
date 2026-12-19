import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.video_utils import (
    generate_preview,
    optimize_video_for_faststart,
    probe_media_streams,
)


def _find_top_level_boxes(filepath: str):
    """Returns list of (box_type, offset) for top-level MP4/MOV boxes."""
    boxes = []
    file_size = os.path.getsize(filepath)
    with open(filepath, "rb") as f:
        pos = 0
        while pos + 8 <= file_size:
            f.seek(pos)
            header = f.read(16)
            if len(header) < 8:
                break
            size, box_type = struct.unpack(">I4s", header[:8])
            if size == 1 and len(header) == 16:
                size = struct.unpack(">Q", header[8:16])[0]
            elif size == 0:
                size = file_size - pos
            boxes.append((box_type.decode("latin1"), pos))
            if size < 8:
                break
            pos += size
    return boxes


def _ffprobe_streams(filepath: str):
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", filepath],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout).get("streams", [])


class TestProbeMediaStreams(unittest.TestCase):
    @patch("app.video_utils.subprocess.run")
    @patch("app.video_utils.os.path.exists", return_value=True)
    def test_skips_apac_spatial_audio_when_aac_present(self, _mock_exists, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "streams": [
                    {"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "hvc1"},
                    {"codec_type": "audio", "codec_name": "none", "codec_tag_string": "apac"},
                    {"codec_type": "audio", "codec_name": "aac", "codec_tag_string": "mp4a"},
                    {"codec_type": "data", "codec_name": "bin_data", "codec_tag_string": "mebx"},
                ]
            })
        )
        info = probe_media_streams("/tmp/iphone_hdr.mov")
        self.assertEqual(info["video_codec"], "hevc")
        self.assertEqual(info["audio_map"], "0:a:1?")
        self.assertTrue(info["has_audio"])

    @patch("app.video_utils.subprocess.run")
    @patch("app.video_utils.os.path.exists", return_value=True)
    def test_prefers_first_aac_over_second_apac(self, _mock_exists, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "streams": [
                    {"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "hvc1"},
                    {"codec_type": "audio", "codec_name": "aac", "codec_tag_string": "mp4a"},
                    {"codec_type": "audio", "codec_name": "apac", "codec_tag_string": "apac"},
                ]
            })
        )
        info = probe_media_streams("/tmp/iphone_hdr.mov")
        self.assertEqual(info["video_codec"], "hevc")
        self.assertEqual(info["audio_map"], "0:a:0?")

    @patch("app.video_utils.subprocess.run")
    @patch("app.video_utils.os.path.exists", return_value=True)
    def test_drops_audio_if_only_apac_present(self, _mock_exists, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "streams": [
                    {"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "hvc1"},
                    {"codec_type": "audio", "codec_name": "none", "codec_tag_string": "apac"},
                ]
            })
        )
        info = probe_media_streams("/tmp/apac_only.mov")
        self.assertEqual(info["video_codec"], "hevc")
        self.assertIsNone(info["audio_map"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class TestHEVCMovFFmpegIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tt_hevc_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_10bit_hevc_mov(self, filename: str) -> str:
        """Creates a short synthetic 1080p 10-bit HEVC .mov with AAC + extra multichannel audio and moov at end."""
        out_path = os.path.join(self.tmpdir, filename)
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1",
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
            "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1",
            "-x265-params", "log-level=error",
            "-c:a:0", "aac", "-ac:a:0", "2",
            "-c:a:1", "aac", "-ac:a:1", "4",
            out_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            self.skipTest(f"libx265 10-bit not supported in this ffmpeg build: {res.stderr}")
        return out_path

    def test_faststart_and_preview_on_10bit_hevc_mov(self):
        mov_path = self._create_10bit_hevc_mov("iphone_10bit_hdr.mov")

        # Confirm moov starts after mdat in raw recording
        raw_boxes = dict(_find_top_level_boxes(mov_path))
        self.assertIn("moov", raw_boxes)
        self.assertIn("mdat", raw_boxes)
        self.assertGreater(raw_boxes["moov"], raw_boxes["mdat"])

        # 1. FastStart optimization must succeed on HEVC .mov (not crash with h264_metadata)
        self.assertTrue(optimize_video_for_faststart(mov_path))
        opt_boxes = dict(_find_top_level_boxes(mov_path))
        self.assertLess(opt_boxes["moov"], opt_boxes["mdat"])

        # 2. Preview generation must output browser-playable 8-bit yuv420p H.264 + stereo AAC + faststart
        preview_480 = os.path.join(self.tmpdir, "preview_480p.mp4")
        self.assertTrue(generate_preview(mov_path, preview_480, target_height=480))

        streams = _ffprobe_streams(preview_480)
        video_streams = [s for s in streams if s["codec_type"] == "video"]
        audio_streams = [s for s in streams if s["codec_type"] == "audio"]
        self.assertEqual(len(video_streams), 1)
        self.assertEqual(video_streams[0]["codec_name"], "h264")
        self.assertEqual(video_streams[0]["pix_fmt"], "yuv420p")
        self.assertEqual(video_streams[0]["height"], 480)
        self.assertEqual(len(audio_streams), 1)
        self.assertEqual(audio_streams[0]["codec_name"], "aac")
        self.assertEqual(audio_streams[0]["channels"], 2)

        prev_boxes = dict(_find_top_level_boxes(preview_480))
        self.assertLess(prev_boxes["moov"], prev_boxes["mdat"])

    def test_faststart_on_h264_mp4(self):
        mp4_path = os.path.join(self.tmpdir, "standard_h264.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=1",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                mp4_path,
            ],
            capture_output=True,
            check=True,
        )
        self.assertTrue(optimize_video_for_faststart(mp4_path))
        opt_boxes = dict(_find_top_level_boxes(mp4_path))
        self.assertLess(opt_boxes["moov"], opt_boxes["mdat"])


if __name__ == "__main__":
    unittest.main()
