import unittest
from unittest.mock import MagicMock, patch
import os
import sys
import json

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app.models import Match, RenderJob, RenderOptions
from app.video_utils import extract_video_metadata
from app.render_adapter import execute_render_job


class TestAudioSyncRegression(unittest.TestCase):
    @patch("subprocess.run")
    @patch("os.path.exists", return_value=True)
    def test_extract_video_metadata_unrounded_fps(self, mock_exists, mock_subprocess):
        """Verify extract_video_metadata preserves full floating-point precision for 59.94 / 29.97 FPS NTSC streams."""
        ffprobe_output = {
            "streams": [
                {
                    "r_frame_rate": "60000/1001",
                    "duration": "120.5",
                    "width": 1920,
                    "height": 1080
                }
            ]
        }
        mock_subprocess.return_value = MagicMock(returncode=0, stdout=json.dumps(ffprobe_output))

        meta = extract_video_metadata("/dummy/path/match.mp4")
        expected_fps = 60000.0 / 1001.0
        self.assertAlmostEqual(meta["fps"], expected_fps, places=8)
        self.assertNotEqual(meta["fps"], round(expected_fps, 2))

    @patch("subprocess.Popen")
    @patch("subprocess.run")
    def test_render_adapter_probes_exact_r_frame_rate_and_sample_rate(self, mock_run, mock_popen):
        """Verify execute_render_job probes r_frame_rate directly and enforces 48000 Hz audio sample rate."""
        # Setup ffprobe mocks for stream metadata inspection
        def side_effect_run(cmd, *args, **kwargs):
            mock_res = MagicMock()
            mock_res.returncode = 0
            cmd_str = " ".join(cmd)
            if "r_frame_rate" in cmd_str:
                mock_res.stdout = json.dumps({
                    "streams": [{
                        "r_frame_rate": "60000/1001",
                        "width": 1920,
                        "height": 1080
                    }]
                })
            elif "color_space" in cmd_str:
                mock_res.stdout = "bt709,bt709,bt709"
            else:
                mock_res.stdout = ""
            return mock_res

        mock_run.side_effect = side_effect_run

        mock_process = MagicMock()
        mock_process.wait.return_value = 0
        mock_popen.return_value = mock_process

        match_id = "match_audio_sync_test"
        render_id = "render_audio_sync_test"

        test_match = Match(
            id=match_id,
            name="Audio Sync Regression Test",
            player1="Player A",
            player2="Player B",
            video_filename=f"{match_id}.mp4",
            events=[
                {"start": 0.0, "end": 5.0, "winner": "Player A", "game": 1, "isHighlight": True}
            ],
            renders=[
                RenderJob(
                    id=render_id,
                    type="full_match",
                    options=RenderOptions(include_scoreboard=True, include_game_cards=True),
                    status="rendering",
                    progress=0,
                    stage="Queued"
                )
            ]
        )

        mock_db = MagicMock()
        mock_db.get_match.return_value = test_match.model_dump()

        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            mock_storage = MagicMock()
            mock_storage.bucket_name = None
            mock_storage.base_dir = tmpdir

            # Create dummy raw video file to bypass download check
            raw_file = os.path.join(tmpdir, f"uploads/{match_id}.mp4")
            os.makedirs(os.path.dirname(raw_file), exist_ok=True)
            with open(raw_file, "wb") as f:
                f.write(b"dummy")

            execute_render_job(match_id, render_id, mock_db, mock_storage)

        # Inspect subprocess ffmpeg commands executed
        ffmpeg_cmds = [call_item[0][0] for call_item in mock_popen.call_args_list if call_item[0][0][0] == "ffmpeg"]
        self.assertTrue(len(ffmpeg_cmds) > 0)

        expected_fps_str = str(60000.0 / 1001.0)
        for cmd in ffmpeg_cmds:
            if "-f" in cmd and "concat" in cmd:
                continue
            # Ensure -r matches the exact probed FPS string
            self.assertIn("-r", cmd)
            r_idx = cmd.index("-r")
            self.assertEqual(cmd[r_idx + 1], expected_fps_str)

            # Ensure -ar 48000 is explicitly enforced for audio alignment
            self.assertIn("-ar", cmd)
            ar_idx = cmd.index("-ar")
            self.assertEqual(cmd[ar_idx + 1], "48000")

    def test_build_ffmpeg_card_cmd(self):
        from app.render_adapter import build_ffmpeg_card_cmd
        cmd = build_ffmpeg_card_cmd(
            card_path="/tmp/card.png",
            duration=2.0,
            width=1920,
            height=1080,
            encoder="libx264",
            encoder_opts=["-preset", "superfast"],
            color_primaries="bt709",
            color_trc="bt709",
            color_space="bt709",
            output_fps="59.94005994005994",
            output_path="/tmp/card.mp4"
        )
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(
            cmd[cmd.index("-vf") + 1],
            "scale=1920:1080:in_range=pc:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1"
        )
        self.assertEqual(
            cmd[cmd.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"
        )
        self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
        self.assertIn("-ar", cmd)
        self.assertEqual(cmd[cmd.index("-ar") + 1], "48000")
        self.assertIn("-r", cmd)
        self.assertEqual(cmd[cmd.index("-r") + 1], "59.94005994005994")
        self.assertEqual(cmd[-1], "/tmp/card.mp4")

    def test_build_ffmpeg_clip_cmd(self):
        from app.render_adapter import build_ffmpeg_clip_cmd
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png") as tmp_ov:
            cmd = build_ffmpeg_clip_cmd(
                start_time=10.0,
                end_time=15.5,
                video_input_source="/tmp/input.mp4",
                overlay_path=tmp_ov.name,
                width=1920,
                height=1080,
                encoder="libx264",
                encoder_opts=["-preset", "superfast"],
                color_primaries="bt709",
                color_trc="bt709",
                color_space="bt709",
                output_fps="59.94005994005994",
                output_path="/tmp/clip.mp4"
            )
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIn("-ss", cmd)
            self.assertEqual(cmd[cmd.index("-ss") + 1], "10.0")
            self.assertIn("-to", cmd)
            self.assertEqual(cmd[cmd.index("-to") + 1], "15.5")
            self.assertIn("-ar", cmd)
            self.assertEqual(cmd[cmd.index("-ar") + 1], "48000")
            self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
            self.assertEqual(
                cmd[cmd.index("-bsf:v") + 1],
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"
            )
            fg = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("[0:v]scale=1920:1080:out_range=tv,format=yuv420p,setsar=1[vscaled]", fg)
            self.assertIn("[1:v]scale=in_range=pc:out_color_matrix=bt709:out_range=tv,format=yuva420p[ov]", fg)
            self.assertIn("[vscaled][ov]overlay=0:0[outv]", fg)

    def test_build_ffmpeg_concat_cmd(self):
        from app.render_adapter import build_ffmpeg_concat_cmd
        cmd = build_ffmpeg_concat_cmd("/tmp/concat_list.txt", "/tmp/final.mp4", color_primaries="bt709", color_trc="bt709", color_space="bt709")
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-f", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "concat")
        self.assertIn("-bsf:v", cmd)
        self.assertEqual(
            cmd[cmd.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"
        )
        self.assertIn("-color_primaries", cmd)
        self.assertEqual(cmd[cmd.index("-color_primaries") + 1], "bt709")
        self.assertIn("-color_trc", cmd)
        self.assertEqual(cmd[cmd.index("-color_trc") + 1], "bt709")
        self.assertIn("-colorspace", cmd)
        self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
        self.assertIn("-color_range", cmd)
        self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
        self.assertEqual(cmd[-1], "/tmp/final.mp4")

    def test_get_nclc_codes(self):
        from app.render_adapter import get_nclc_codes
        cp, ct, cs = get_nclc_codes("bt709", "bt709", "bt709")
        self.assertEqual((cp, ct, cs), (1, 1, 1))

        cp_hdr, ct_hdr, cs_hdr = get_nclc_codes("bt2020", "arib-std-b67", "bt2020nc")
        self.assertEqual((cp_hdr, ct_hdr, cs_hdr), (9, 18, 9))

    @patch("subprocess.run")
    def test_probe_video_stream_info_zero_division_fps(self, mock_run):
        """Verify probe_video_stream_info handles 0/0 division by zero in r_frame_rate gracefully."""
        from app.render_adapter import probe_video_stream_info
        mock_res = MagicMock(returncode=0)
        mock_res.stdout = json.dumps({
            "streams": [{
                "r_frame_rate": "0/0",
                "width": 1920,
                "height": 1080
            }]
        })
        mock_run.return_value = mock_res

        info = probe_video_stream_info("/tmp/dummy.mp4", default_fps=29.97)
        self.assertEqual(info["output_fps"], "29.97")

    @patch("subprocess.run")
    def test_probe_video_stream_info_odd_dimensions_rescaling(self, mock_run):
        """Verify 4K / odd dimensions are capped at 1080p and rounded to even numbers for H.264 compatibility."""
        from app.render_adapter import probe_video_stream_info
        mock_res = MagicMock(returncode=0)
        mock_res.stdout = json.dumps({
            "streams": [{
                "r_frame_rate": "60/1",
                "width": 3840,
                "height": 2160
            }]
        })
        mock_run.return_value = mock_res

        info = probe_video_stream_info("/tmp/dummy.mp4")
        self.assertEqual(info["width"], 1920)
        self.assertEqual(info["height"], 1080)
        self.assertEqual(info["width"] % 2, 0)
        self.assertEqual(info["height"] % 2, 0)

    @patch("subprocess.run")
    def test_probe_video_stream_info_hdr_detection(self, mock_run):
        """Verify HDR video transfer characteristics (arib-std-b67 / HLG) set is_hdr to True."""
        from app.render_adapter import probe_video_stream_info
        mock_res = MagicMock(returncode=0)
        mock_res.stdout = json.dumps({
            "streams": [{
                "r_frame_rate": "60/1",
                "width": 1920,
                "height": 1080,
                "color_space": "bt2020nc",
                "color_transfer": "arib-std-b67",
                "color_primaries": "bt2020"
            }]
        })
        mock_run.return_value = mock_res

        info = probe_video_stream_info("/tmp/dummy.mp4")
        self.assertTrue(info["is_hdr"])
        self.assertEqual(info["color_space"], "bt2020nc")

    @patch("subprocess.run")
    def test_probe_video_stream_info_partial_hdr_metadata(self, mock_run):
        """Verify HDR transfer with unknown primaries/space still detects HDR and fills BT.2020 defaults."""
        from app.render_adapter import probe_video_stream_info
        mock_res = MagicMock(returncode=0)
        mock_res.stdout = json.dumps({
            "streams": [{
                "r_frame_rate": "60/1",
                "width": 1920,
                "height": 1080,
                "color_space": "unknown",
                "color_transfer": "arib-std-b67",
                "color_primaries": "unknown"
            }]
        })
        mock_run.return_value = mock_res

        info = probe_video_stream_info("/tmp/dummy.mp4")
        self.assertTrue(info["is_hdr"])
        self.assertEqual(info["color_trc"], "arib-std-b67")
        self.assertEqual(info["color_space"], "bt2020nc")
        self.assertEqual(info["color_primaries"], "bt2020")

    @patch("subprocess.run", side_effect=RuntimeError("ffprobe failure"))
    def test_probe_video_stream_info_ffprobe_failure(self, mock_run):
        """Verify probe_video_stream_info falls back to default width, height, and FPS if ffprobe fails."""
        from app.render_adapter import probe_video_stream_info
        info = probe_video_stream_info("/tmp/dummy.mp4", default_width=1280, default_height=720, default_fps=25.0)
        self.assertEqual(info["width"], 1280)
        self.assertEqual(info["height"], 720)
        self.assertEqual(info["output_fps"], "25.0")

    def test_build_ffmpeg_clip_cmd_without_overlay(self):
        """Verify build_ffmpeg_clip_cmd constructs simpler filter graph when overlay_path is None."""
        from app.render_adapter import build_ffmpeg_clip_cmd
        cmd = build_ffmpeg_clip_cmd(
            start_time=5.0,
            end_time=12.0,
            video_input_source="/tmp/input.mp4",
            overlay_path=None,
            width=1920,
            height=1080,
            encoder="libx264",
            encoder_opts=["-preset", "superfast"],
            color_primaries="bt709",
            color_trc="bt709",
            color_space="bt709",
            output_fps="30",
            output_path="/tmp/clip.mp4"
        )
        self.assertEqual(
            cmd[cmd.index("-filter_complex") + 1],
            "[0:v]scale=1920:1080:out_range=tv,format=yuv420p,setsar=1[vscaled]"
        )
        self.assertEqual(cmd[cmd.index("-map") + 1], "[vscaled]")

    def test_build_ffmpeg_clip_cmd_hdr_hlg_tonemaps_to_bt709_sdr(self):
        """Verify HDR HLG (iPhone Dolby Vision 8.4) clips tone-map cleanly to BT.709/sRGB (NCLC 1-13-1) TV-range."""
        from app.render_adapter import build_ffmpeg_clip_cmd
        cmd = build_ffmpeg_clip_cmd(
            start_time=0.0,
            end_time=5.0,
            video_input_source="/tmp/iphone_hdr.mov",
            overlay_path=None,
            width=1920,
            height=1080,
            encoder="libx264",
            encoder_opts=["-preset", "superfast"],
            color_primaries="bt2020",
            color_trc="arib-std-b67",
            color_space="bt2020nc",
            output_fps="60.0",
            output_path="/tmp/clip_sdr.mp4",
            is_hdr=True,
        )
        fg = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc", fg)
        self.assertIn("zscale=w=1920:h=1080:t=linear:npl=100", fg)
        self.assertIn("tonemap=tonemap=hable:desat=0", fg)
        self.assertIn("zscale=t=iec61966-2-1:m=bt709:r=tv,format=yuv420p,setsar=1", fg)
        self.assertEqual(cmd[cmd.index("-color_primaries") + 1], "bt709")
        self.assertEqual(cmd[cmd.index("-color_trc") + 1], "iec61966-2-1")
        self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
        self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
        self.assertEqual(
            cmd[cmd.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=1:transfer_characteristics=13:matrix_coefficients=1:video_full_range_flag=0"
        )

    def test_build_hdr_to_sdr_filter_bt2020_sdr_skips_tonemap(self):
        """Verify BT.2020 SDR (bt2020-10 transfer) converts gamut to BT.709/sRGB without applying HDR tonemap."""
        from app.render_adapter import build_hdr_to_sdr_filter
        flt = build_hdr_to_sdr_filter(1920, 1080, "bt2020", "bt2020-10", "bt2020nc")
        self.assertIn("zscale=w=1920:h=1080:p=bt709:t=iec61966-2-1:m=bt709:r=tv", flt)
        self.assertNotIn("tonemap=", flt)

    @patch("subprocess.Popen")
    @patch("subprocess.run")
    def test_execute_render_job_hdr_normalizes_cards_clips_and_concat_to_bt709_tv(self, mock_run, mock_popen):
        """Verify execute_render_job emits consistent NCLC 1-13-1 TV-range tags across cards, clips, and concat for HDR sources."""
        def side_effect_run(cmd, *args, **kwargs):
            mock_res = MagicMock(returncode=0)
            if "r_frame_rate" in " ".join(cmd):
                mock_res.stdout = json.dumps({
                    "streams": [{
                        "r_frame_rate": "60/1",
                        "width": 1920,
                        "height": 1080,
                        "color_space": "bt2020nc",
                        "color_transfer": "arib-std-b67",
                        "color_primaries": "bt2020",
                    }]
                })
            else:
                mock_res.stdout = ""
            return mock_res

        mock_run.side_effect = side_effect_run
        def fake_popen(cmd, *args, **kwargs):
            if cmd and cmd[0] == "ffmpeg" and len(cmd) > 1:
                out_path = cmd[-1]
                parent = os.path.dirname(out_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"fake_segment_bytes")
            mock_proc = MagicMock()
            mock_proc.wait.return_value = 0
            mock_proc.poll.return_value = 0
            mock_proc.returncode = 0
            return mock_proc
        mock_popen.side_effect = fake_popen

        match_id = "match_hdr_parity_test"
        render_id = "render_hdr_parity_test"
        test_match = Match(
            id=match_id,
            name="HDR Parity Test",
            player1="Player A",
            player2="Player B",
            video_filename=f"{match_id}.mov",
            events=[{"start": 0.0, "end": 4.0, "winner": "Player A", "game": 1, "isHighlight": True}],
            renders=[
                RenderJob(
                    id=render_id,
                    type="full_match",
                    options=RenderOptions(include_scoreboard=True, include_game_cards=True),
                    status="rendering",
                    progress=0,
                    stage="Queued"
                )
            ]
        )
        mock_db = MagicMock()
        mock_db.get_match.return_value = test_match.model_dump()

        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            mock_storage = MagicMock()
            mock_storage.bucket_name = None
            mock_storage.base_dir = tmpdir

            raw_file = os.path.join(tmpdir, f"uploads/{match_id}.mov")
            os.makedirs(os.path.dirname(raw_file), exist_ok=True)
            with open(raw_file, "wb") as f:
                f.write(b"dummy")

            execute_render_job(match_id, render_id, mock_db, mock_storage)

        ffmpeg_cmds = [c[0][0] for c in mock_popen.call_args_list if c[0][0][0] == "ffmpeg"]
        # Expect: card_game_1, clip_event_0, concat
        self.assertEqual(len(ffmpeg_cmds), 3)
        expected_bsf = "h264_metadata=colour_primaries=1:transfer_characteristics=13:matrix_coefficients=1:video_full_range_flag=0"

        for cmd in ffmpeg_cmds:
            self.assertEqual(cmd[cmd.index("-color_primaries") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-color_trc") + 1], "iec61966-2-1")
            self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
            self.assertEqual(cmd[cmd.index("-bsf:v") + 1], expected_bsf)

        # Card command normalizes RGB PNG to TV range + SAR 1:1
        card_cmd = ffmpeg_cmds[0]
        self.assertIn("in_range=pc:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1", card_cmd[card_cmd.index("-vf") + 1])

        # Clip command runs HDR tone-mapping to BT.709/sRGB SDR and converts overlay with bt709 matrix
        clip_cmd = ffmpeg_cmds[1]
        clip_fg = clip_cmd[clip_cmd.index("-filter_complex") + 1]
        self.assertIn("tonemap=tonemap=hable:desat=0", clip_fg)
        self.assertIn("zscale=t=iec61966-2-1:m=bt709:r=tv", clip_fg)
        self.assertIn("[1:v]scale=in_range=pc:out_color_matrix=bt709:out_range=tv,format=yuva420p[ov]", clip_fg)

    @patch("subprocess.run")
    def test_probe_video_stream_info_pq_hdr10_detection(self, mock_run):
        """Verify HDR10 / PQ (smpte2084) streams set is_hdr=True."""
        from app.render_adapter import probe_video_stream_info
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({
            "streams": [{
                "r_frame_rate": "60/1",
                "width": 1920,
                "height": 1080,
                "color_space": "bt2020nc",
                "color_transfer": "smpte2084",
                "color_primaries": "bt2020"
            }]
        }))
        info = probe_video_stream_info("/tmp/hdr10.mp4")
        self.assertTrue(info["is_hdr"])
        self.assertEqual(info["color_trc"], "smpte2084")

    def test_build_ffmpeg_clip_cmd_hdr_pq_with_overlay_uses_bt709_overlay_matrix(self):
        """Verify PQ / HDR10 clip with scoreboard overlay tone-maps and uses bt709 (not bt2020) matrix for overlay."""
        from app.render_adapter import build_ffmpeg_clip_cmd
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png") as tmp_ov:
            cmd = build_ffmpeg_clip_cmd(
                start_time=1.0,
                end_time=4.0,
                video_input_source="/tmp/hdr10.mov",
                overlay_path=tmp_ov.name,
                width=1920,
                height=1080,
                encoder="libx264",
                encoder_opts=["-preset", "superfast"],
                color_primaries="bt2020",
                color_trc="smpte2084",
                color_space="bt2020nc",
                output_fps="60.0",
                output_path="/tmp/clip_pq.mp4",
                is_hdr=True,
            )
            fg = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc", fg)
            self.assertIn("tonemap=tonemap=hable:desat=0", fg)
            self.assertIn("[1:v]scale=in_range=pc:out_color_matrix=bt709:out_range=tv,format=yuva420p[ov]", fg)
            self.assertNotIn("out_color_matrix=bt2020", fg)

    def test_bt2020_non_hdr_edge_cases_never_apply_tonemap(self):
        """Verify wide-gamut non-HDR streams gamut-map to BT.709/sRGB without darkening SDR via tonemap."""
        from tt_video_editor.color_utils import (
            parse_stream_color_metadata,
            build_hdr_to_sdr_filter,
            get_nclc_codes,
            get_scale_color_matrix,
            resolve_output_color_metadata,
        )

        # 1. bt2020 primaries + bt709 transfer/space
        meta1 = parse_stream_color_metadata({
            "color_primaries": "bt2020",
            "color_transfer": "bt709",
            "color_space": "bt709",
        })
        self.assertTrue(meta1["is_hdr"])
        f1 = build_hdr_to_sdr_filter(1920, 1080, meta1["color_primaries"], meta1["color_trc"], meta1["color_space"])
        self.assertIn("setparams=color_primaries=bt2020:color_trc=bt709:colorspace=bt709", f1)
        self.assertIn("zscale=w=1920:h=1080:p=bt709:t=iec61966-2-1:m=bt709:r=tv", f1)
        self.assertNotIn("tonemap=", f1)

        # 2. bt2020nc + iec61966-2-1 / smpte170m / gamma22 (mapped to bt470m for setparams)
        for trc, expected_sp_trc in [
            ("iec61966-2-1", "iec61966-2-1"),
            ("smpte170m", "smpte170m"),
            ("gamma22", "bt470m"),
        ]:
            flt = build_hdr_to_sdr_filter(1920, 1080, "bt2020", trc, "bt2020nc")
            self.assertIn(f"color_trc={expected_sp_trc}", flt)
            self.assertNotIn("tonemap=", flt)

        # 3. bt2020-10 transfer with unspecified/reserved space & primaries
        meta3 = parse_stream_color_metadata({
            "color_space": "unspecified",
            "color_transfer": "bt2020-10",
            "color_primaries": "reserved",
        })
        self.assertTrue(meta3["is_hdr"])
        self.assertEqual(meta3["color_space"], "bt2020nc")
        self.assertEqual(meta3["color_primaries"], "bt2020")
        f3 = build_hdr_to_sdr_filter(1920, 1080, meta3["color_primaries"], meta3["color_trc"], meta3["color_space"])
        self.assertNotIn("tonemap=", f3)

        # 4. Unsupported/None values are handled defensively without crashing
        self.assertEqual(get_nclc_codes(None, "", "unknown"), (1, 1, 1))
        self.assertEqual(get_scale_color_matrix(None), "bt709")
        self.assertEqual(resolve_output_color_metadata(None, "unspecified", None, is_hdr=False), ("bt709", "bt709", "bt709"))
        f_unsup = build_hdr_to_sdr_filter(1280, 720, "film", "log100", "ycgco")
        self.assertIn("setparams=color_primaries=bt2020:color_trc=bt709:colorspace=bt2020nc", f_unsup)
        self.assertNotIn("tonemap=", f_unsup)

    def test_non_bt709_sdr_preserves_sdr_metadata(self):
        """Verify standard non-BT.709 SDR (smpte170m, smpte432 Display P3) preserves SDR tags when is_hdr=False."""
        from app.render_adapter import build_ffmpeg_card_cmd, build_ffmpeg_clip_cmd, parse_stream_color_metadata

        meta_601 = parse_stream_color_metadata({
            "color_primaries": "smpte170m",
            "color_transfer": "smpte170m",
            "color_space": "smpte170m",
        })
        self.assertFalse(meta_601["is_hdr"])
        card_601 = build_ffmpeg_card_cmd(
            "/tmp/card.png", 2.0, 1280, 720, "libx264", ["-preset", "superfast"],
            "smpte170m", "smpte170m", "smpte170m", "30", "/tmp/card_601.mp4", is_hdr=False
        )
        self.assertIn("out_color_matrix=smpte170m", card_601[card_601.index("-vf") + 1])
        self.assertEqual(card_601[card_601.index("-color_primaries") + 1], "smpte170m")
        self.assertEqual(
            card_601[card_601.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=6:transfer_characteristics=6:matrix_coefficients=6:video_full_range_flag=0"
        )

        meta_p3 = parse_stream_color_metadata({
            "color_primaries": "smpte432",
            "color_transfer": "bt709",
            "color_space": "bt709",
        })
        self.assertFalse(meta_p3["is_hdr"])
        clip_p3 = build_ffmpeg_clip_cmd(
            0.0, 3.0, "/tmp/p3.mov", None, 1920, 1080, "libx264", ["-preset", "superfast"],
            "smpte432", "bt709", "bt709", "30", "/tmp/p3_out.mp4", is_hdr=False
        )
        self.assertEqual(clip_p3[clip_p3.index("-color_primaries") + 1], "smpte432")
        self.assertEqual(
            clip_p3[clip_p3.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=12:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"
        )

    def test_build_ffmpeg_card_and_concat_cmd_with_is_hdr_true(self):
        """Verify direct calls to card and concat builders with is_hdr=True normalize to NCLC 1-13-1 TV-range."""
        from app.render_adapter import build_ffmpeg_card_cmd, build_ffmpeg_concat_cmd

        expected_bsf = "h264_metadata=colour_primaries=1:transfer_characteristics=13:matrix_coefficients=1:video_full_range_flag=0"
        card_cmd = build_ffmpeg_card_cmd(
            "/tmp/card.png", 2.0, 1920, 1080, "libx264", ["-preset", "superfast"],
            "bt2020", "arib-std-b67", "bt2020nc", "60.0", "/tmp/card.mp4", is_hdr=True
        )
        self.assertIn("out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1", card_cmd[card_cmd.index("-vf") + 1])
        self.assertEqual(card_cmd[card_cmd.index("-color_primaries") + 1], "bt709")
        self.assertEqual(card_cmd[card_cmd.index("-color_trc") + 1], "iec61966-2-1")
        self.assertEqual(card_cmd[card_cmd.index("-colorspace") + 1], "bt709")
        self.assertEqual(card_cmd[card_cmd.index("-color_range") + 1], "tv")
        self.assertEqual(card_cmd[card_cmd.index("-bsf:v") + 1], expected_bsf)

        concat_cmd = build_ffmpeg_concat_cmd(
            "/tmp/list.txt", "/tmp/out.mp4",
            color_primaries="bt2020", color_trc="arib-std-b67", color_space="bt2020nc", is_hdr=True
        )
        self.assertEqual(concat_cmd[concat_cmd.index("-color_primaries") + 1], "bt709")
        self.assertEqual(concat_cmd[concat_cmd.index("-color_trc") + 1], "iec61966-2-1")
        self.assertEqual(concat_cmd[concat_cmd.index("-colorspace") + 1], "bt709")
        self.assertEqual(concat_cmd[concat_cmd.index("-color_range") + 1], "tv")
        self.assertEqual(concat_cmd[concat_cmd.index("-bsf:v") + 1], expected_bsf)

    @patch("app.job_queue.run_throttled_subprocess")
    def test_optimize_video_for_faststart_preserves_source_color_metadata(self, mock_throttled):
        """Verify optimize_video_for_faststart is a pure -c copy +faststart remux without overriding color/H.264 tags."""
        from app.video_utils import optimize_video_for_faststart
        import tempfile

        def fake_run(cmd, **kwargs):
            with open(cmd[-1], "wb") as f:
                f.write(b"faststart-bytes")
            return MagicMock(returncode=0, stderr="")

        mock_throttled.side_effect = fake_run

        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "iphone_hdr.mov")
            with open(src, "wb") as f:
                f.write(b"raw-hevc-hdr")
            ok = optimize_video_for_faststart(src)

        self.assertTrue(ok)
        cmd = mock_throttled.call_args[0][0]
        self.assertIn("-movflags", cmd)
        self.assertIn("+faststart", cmd)
        self.assertNotIn("-bsf:v", cmd)
        self.assertNotIn("-color_primaries", cmd)
        self.assertNotIn("-color_trc", cmd)
        self.assertNotIn("-colorspace", cmd)

    @patch("app.video_utils.subprocess.Popen")
    @patch("app.video_utils.subprocess.run")
    def test_generate_preview_tonemaps_hdr_to_8bit_bt709(self, mock_run, mock_popen):
        """Verify generate_preview tone-maps HDR sources to 8-bit yuv420p BT.709/sRGB (NCLC 1-13-1) with dynamic height scaling."""
        from app.video_utils import generate_preview
        import tempfile

        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({
            "streams": [{
                "color_space": "bt2020nc",
                "color_transfer": "arib-std-b67",
                "color_primaries": "bt2020",
            }]
        }))

        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            with open(cmd[-1], "wb") as f:
                f.write(b"preview-mp4")
            proc = MagicMock()
            proc.pid = 43211
            proc.returncode = 0
            proc.stderr = MagicMock()
            proc.stderr.read.return_value = ""
            proc.wait.return_value = 0
            proc.poll.return_value = 0
            return proc

        mock_popen.side_effect = fake_popen

        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "iphone_hdr.mov")
            out = os.path.join(tmpdir, "preview_720p.mp4")
            with open(src, "wb") as f:
                f.write(b"raw")
            ok = generate_preview(src, out, target_height=720)

        self.assertTrue(ok)
        cmd = captured["cmd"]
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("zscale=w=-2:h='min(720,ih)':t=linear:npl=100", vf)
        self.assertIn("tonemap=tonemap=hable:desat=0", vf)
        self.assertIn("zscale=t=iec61966-2-1:m=bt709:r=tv", vf)
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
        self.assertEqual(cmd[cmd.index("-color_primaries") + 1], "bt709")
        self.assertEqual(cmd[cmd.index("-color_trc") + 1], "iec61966-2-1")
        self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
        self.assertEqual(
            cmd[cmd.index("-bsf:v") + 1],
            "h264_metadata=colour_primaries=1:transfer_characteristics=13:matrix_coefficients=1:video_full_range_flag=0"
        )
        self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")

    def test_real_ffmpeg_hdr_hlg_card_clip_concat_and_preview_smoke(self):
        """Real-FFmpeg end-to-end smoke test verifying 10-bit HLG -> NCLC 1-13-1 SDR parity across card, clip, concat, and preview."""
        import shutil
        import subprocess
        import tempfile
        from PIL import Image
        from app.render_adapter import (
            probe_video_stream_info,
            build_ffmpeg_card_cmd,
            build_ffmpeg_clip_cmd,
            build_ffmpeg_concat_cmd,
        )
        from app.video_utils import generate_preview

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe not installed")

        with tempfile.TemporaryDirectory() as tmpdir:
            # Synthesize a tiny 10-bit HLG BT.2020 source video (320x180, 0.2s)
            hdr_src = os.path.join(tmpdir, "hlg_source.mov")
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=320x180:duration=0.2:rate=30,format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc:range=tv",
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-t", "0.2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
                "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc", "-color_range", "tv",
                "-c:a", "aac", "-shortest", hdr_src
            ], check=True)

            info = probe_video_stream_info(hdr_src)
            self.assertTrue(info["is_hdr"])

            card_png = os.path.join(tmpdir, "card.png")
            overlay_png = os.path.join(tmpdir, "overlay.png")
            Image.new("RGB", (info["width"], info["height"]), (10, 10, 15)).save(card_png)
            Image.new("RGBA", (info["width"], info["height"]), (0, 0, 0, 0)).save(overlay_png)

            card_mp4 = os.path.join(tmpdir, "card.mp4")
            clip_mp4 = os.path.join(tmpdir, "clip.mp4")
            final_mp4 = os.path.join(tmpdir, "final.mp4")
            preview_mp4 = os.path.join(tmpdir, "preview.mp4")
            enc_opts = ["-preset", "ultrafast", "-crf", "23", "-threads", "1"]

            subprocess.run(build_ffmpeg_card_cmd(
                card_png, 0.2, info["width"], info["height"], "libx264", enc_opts,
                info["color_primaries"], info["color_trc"], info["color_space"],
                info["output_fps"], card_mp4, is_hdr=info["is_hdr"]
            ), check=True, capture_output=True)

            subprocess.run(build_ffmpeg_clip_cmd(
                0.0, 0.2, hdr_src, overlay_png, info["width"], info["height"], "libx264", enc_opts,
                info["color_primaries"], info["color_trc"], info["color_space"],
                info["output_fps"], clip_mp4, is_hdr=info["is_hdr"]
            ), check=True, capture_output=True)

            concat_list = os.path.join(tmpdir, "concat.txt")
            with open(concat_list, "w") as f:
                f.write(f"file '{card_mp4}'\nfile '{clip_mp4}'\n")
            subprocess.run(build_ffmpeg_concat_cmd(
                concat_list, final_mp4,
                info["color_primaries"], info["color_trc"], info["color_space"],
                is_hdr=info["is_hdr"]
            ), check=True, capture_output=True)

            self.assertTrue(generate_preview(hdr_src, preview_mp4, target_height=180))

            for out_path in (card_mp4, clip_mp4, final_mp4, preview_mp4):
                p = subprocess.run([
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=pix_fmt,color_range,color_space,color_transfer,color_primaries,sample_aspect_ratio",
                    "-of", "json", out_path
                ], capture_output=True, text=True, check=True)
                st = json.loads(p.stdout)["streams"][0]
                self.assertEqual(st["pix_fmt"], "yuv420p")
                self.assertEqual(st["color_range"], "tv")
                self.assertEqual(st["color_primaries"], "bt709")
                self.assertEqual(st["color_transfer"], "iec61966-2-1")
                self.assertEqual(st["color_space"], "bt709")
                self.assertEqual(st["sample_aspect_ratio"], "1:1")


if __name__ == "__main__":
    unittest.main()
