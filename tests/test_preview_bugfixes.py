import os
import sys
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

_DEFAULT_TEST_DIR = os.path.join(tempfile.gettempdir(), "tt_preview_fixes_default")
os.environ.setdefault("DB_TYPE", "local")
os.environ.setdefault("STORAGE_TYPE", "local")
os.environ.setdefault("LOCAL_STORAGE_DIR", _DEFAULT_TEST_DIR)
os.environ.setdefault("SQLITE_DB_PATH", os.path.join(_DEFAULT_TEST_DIR, "metadata.db"))

from fastapi.testclient import TestClient

import app.main as main_mod
import app.render_adapter as render_adapter_mod
from app.database import DynamoDBRepository, SQLiteRepository
from app.models import Event, Match, RenderJob, RenderOptions
from app.storage import LocalStorageProvider, S3StorageProvider
from app.video_utils import (
    _lower_process_priority,
    generate_480p_preview,
    generate_720p_preview,
    generate_preview,
)


def _reset_preview_and_render_state():
    """Reset module-level preview queue and render tracking state between tests."""
    with main_mod._preview_cond:
        main_mod._preview_queue.clear()
        main_mod._preview_queued_set.clear()
        main_mod._preview_hints.clear()
        main_mod._preview_active_match_id = None
        main_mod._active_preview_process = None
        if hasattr(main_mod, "_preview_cancel_event") and main_mod._preview_cancel_event is not None:
            main_mod._preview_cancel_event.clear()
        if hasattr(main_mod, "_active_preview_cancel_event"):
            main_mod._active_preview_cancel_event = None
    with render_adapter_mod._render_state_lock:
        render_adapter_mod.ACTIVE_RENDER_JOBS.clear()
        render_adapter_mod.RUNNING_PROCESSES.clear()
        render_adapter_mod.CANCELLED_RENDER_JOBS.clear()


class TestGeneratePreviewVideoUtils(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tt_preview_utils_")
        self.src_video = os.path.join(self.tmpdir, "input.mov")
        with open(self.src_video, "wb") as f:
            f.write(b"fake video data")
        self.out_video = os.path.join(self.tmpdir, "out_720p.mp4")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @patch("app.video_utils.subprocess.Popen")
    def test_ffmpeg_command_flags_audio_hdr_threads_and_nice(self, mock_popen):
        """Verify yuv420p, bt709 + h264_metadata BSF, AAC 128k, -threads cap, and POSIX nice(19)."""
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            with open(self.out_video, "wb") as f:
                f.write(b"encoded mp4 bytes")
            proc = MagicMock()
            proc.pid = 43210
            proc.returncode = 0
            proc.stderr = MagicMock()
            proc.stderr.read.return_value = ""
            proc.wait.return_value = 0
            proc.poll.return_value = 0
            return proc

        mock_popen.side_effect = fake_popen

        hook_calls = []
        with patch.dict(os.environ, {}, clear=False), patch("app.video_utils.os.setpriority") as mock_setpriority:
            os.environ.pop("PREVIEW_FFMPEG_THREADS", None)
            ok = generate_preview(
                self.src_video,
                self.out_video,
                target_height=720,
                active_process_hook=hook_calls.append,
            )

            self.assertTrue(ok)
            cmd = captured["cmd"]

            # Pixel format and color metadata + H.264 VUI BSF
            self.assertIn("-pix_fmt", cmd)
            self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
            self.assertIn("-bsf:v", cmd)
            self.assertEqual(
                cmd[cmd.index("-bsf:v") + 1],
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
            )
            self.assertEqual(cmd[cmd.index("-color_primaries") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-color_trc") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")

            # AAC re-encode instead of stream copy
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
            self.assertEqual(cmd[cmd.index("-b:a") + 1], "128k")
            self.assertNotIn("copy", cmd)

            # Default thread cap = 1
            self.assertEqual(cmd[cmd.index("-threads") + 1], "1")

            # Fork-safe POSIX priority lowering via os.setpriority (never preexec_fn)
            self.assertNotIn("preexec_fn", captured["kwargs"])
            if os.name == "posix" and hasattr(os, "setpriority") and hasattr(os, "PRIO_PROCESS"):
                mock_setpriority.assert_called_once_with(os.PRIO_PROCESS, 43210, 19)
                # Permission/OSError in setpriority should be swallowed safely
                with patch("app.video_utils.os.setpriority", side_effect=OSError("not permitted")):
                    self.assertFalse(_lower_process_priority(43210))

        # active_process_hook called with proc then None
        self.assertEqual(len(hook_calls), 2)
        self.assertIsNotNone(hook_calls[0])
        self.assertIsNone(hook_calls[1])

    @patch("app.video_utils.subprocess.Popen")
    def test_preview_threads_env_override_and_sanitization(self, mock_popen):
        """Verify PREVIEW_FFMPEG_THREADS respects valid ints and falls back to 1 on bad values."""
        seen_threads = []

        def fake_popen(cmd, **kwargs):
            seen_threads.append(cmd[cmd.index("-threads") + 1])
            with open(self.out_video, "wb") as f:
                f.write(b"ok")
            proc = MagicMock()
            proc.returncode = 0
            proc.stderr = MagicMock()
            proc.stderr.read.return_value = ""
            proc.wait.return_value = 0
            return proc

        mock_popen.side_effect = fake_popen

        for env_val, expected in [("2", "2"), ("0", "1"), ("-4", "1"), ("invalid", "1")]:
            with patch.dict(os.environ, {"PREVIEW_FFMPEG_THREADS": env_val}):
                self.assertTrue(generate_preview(self.src_video, self.out_video, 480))
            self.assertEqual(seen_threads[-1], expected)

    @patch("app.video_utils.subprocess.Popen")
    def test_cancel_before_launch_skips_popen(self, mock_popen):
        """Verify already-set cancel_event returns False immediately without spawning FFmpeg."""
        cancel_event = threading.Event()
        cancel_event.set()
        ok = generate_preview(self.src_video, self.out_video, 720, cancel_event=cancel_event)
        self.assertFalse(ok)
        mock_popen.assert_not_called()

    @patch("app.video_utils.subprocess.Popen")
    def test_cancel_during_execution_terminates_and_cleans_partial_file(self, mock_popen):
        """Verify setting cancel_event mid-encode terminates FFmpeg, removes partial output, and resets hook."""
        import subprocess as sp

        cancel_event = threading.Event()
        hook_calls = []

        # Create partial output file to verify cleanup
        with open(self.out_video, "wb") as f:
            f.write(b"partial corrupt mp4")

        proc = MagicMock()
        proc.stderr = MagicMock()
        proc.stderr.read.return_value = ""
        proc.returncode = -15

        wait_count = {"n": 0}

        def fake_wait(timeout=None):
            wait_count["n"] += 1
            if wait_count["n"] == 1:
                cancel_event.set()
                raise sp.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
            return -15

        proc.wait.side_effect = fake_wait
        mock_popen.return_value = proc

        ok = generate_preview(
            self.src_video,
            self.out_video,
            target_height=720,
            cancel_event=cancel_event,
            active_process_hook=hook_calls.append,
        )

        self.assertFalse(ok)
        proc.terminate.assert_called_once()
        self.assertFalse(os.path.exists(self.out_video))
        self.assertEqual(hook_calls, [proc, None])

    @patch("app.video_utils.subprocess.Popen")
    def test_failed_ffmpeg_cleans_up_partial_output(self, mock_popen):
        """Verify non-zero FFmpeg exit removes partial output file and returns False."""
        with open(self.out_video, "wb") as f:
            f.write(b"corrupt data")

        proc = MagicMock()
        proc.returncode = 1
        proc.stderr = MagicMock()
        proc.stderr.read.side_effect = ["ffmpeg error\n", ""]
        proc.wait.return_value = 1
        mock_popen.return_value = proc

        ok = generate_preview(self.src_video, self.out_video, target_height=480)
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.out_video))

    @patch("app.video_utils.generate_preview")
    def test_convenience_helpers_forward_cancel_and_hook(self, mock_gen):
        """Verify generate_720p_preview and generate_480p_preview forward cancel_event and active_process_hook."""
        mock_gen.return_value = True
        ev = threading.Event()
        hook = MagicMock()

        generate_720p_preview("in.mp4", "out720.mp4", cancel_event=ev, active_process_hook=hook)
        mock_gen.assert_called_with(
            "in.mp4", "out720.mp4", target_height=720, cancel_event=ev, active_process_hook=hook
        )

        generate_480p_preview("in.mp4", "out480.mp4", cancel_event=ev, active_process_hook=hook)
        mock_gen.assert_called_with(
            "in.mp4", "out480.mp4", target_height=480, cancel_event=ev, active_process_hook=hook
        )


class TestStorageGetLocalPath(unittest.TestCase):
    def test_local_storage_get_local_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            provider = LocalStorageProvider(base_dir=tmpdir)
            self.assertEqual(
                provider.get_local_path("uploads/user/m1.mp4"),
                os.path.join(tmpdir, "uploads/user/m1.mp4"),
            )

    @patch("boto3.client")
    def test_s3_storage_get_local_path_returns_none(self, mock_boto):
        provider = S3StorageProvider(bucket_name="my-bucket")
        self.assertIsNone(provider.get_local_path("uploads/user/m1.mp4"))


class TestDatabaseUpdateMatchMetadata(unittest.TestCase):
    def test_sqlite_update_match_metadata_preserves_events_and_renders(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            repo = SQLiteRepository(tmp.name)
            match_id = "meta_sqlite_1"
            repo.create_match({
                "id": match_id,
                "name": "Original Name",
                "player1": "Alice",
                "player2": "Bob",
                "video_filename": "u/m1.mp4",
                "preview_video_filename": "u/m1_720p.mp4",
                "events": [{"start": 1.0, "end": 4.0, "winner": "Alice"}],
                "renders": [{"id": "r1", "type": "highlights", "status": "completed"}],
            })

            # Targeted update
            updated = repo.update_match_metadata(
                match_id, fps=59.94, duration=321.5, width=1920, height=1080
            )
            self.assertEqual(updated["fps"], 59.94)
            self.assertEqual(updated["duration"], 321.5)
            self.assertEqual(updated["width"], 1920)
            self.assertEqual(updated["height"], 1080)
            # Preserved fields
            self.assertEqual(updated["name"], "Original Name")
            self.assertEqual(updated["preview_video_filename"], "u/m1_720p.mp4")
            self.assertEqual(len(updated["events"]), 1)
            self.assertEqual(updated["events"][0]["winner"], "Alice")
            self.assertEqual(len(updated["renders"]), 1)
            self.assertEqual(updated["renders"][0]["id"], "r1")

            # Partial update preserves untouched metadata
            partial = repo.update_match_metadata(match_id, height=2160)
            self.assertEqual(partial["height"], 2160)
            self.assertEqual(partial["width"], 1920)
            self.assertEqual(partial["fps"], 59.94)
            self.assertEqual(partial["duration"], 321.5)

            # All-None returns record without error or overwrite
            noop = repo.update_match_metadata(match_id)
            self.assertEqual(noop["height"], 2160)
            self.assertEqual(len(noop["events"]), 1)

    @patch("boto3.resource")
    def test_dynamodb_update_match_metadata_uses_targeted_update_item_and_decimal(self, mock_boto_res):
        mock_table = MagicMock()
        mock_boto_res.return_value.Table.return_value = mock_table
        repo = DynamoDBRepository(table_name="test_table")

        mock_table.update_item.return_value = {
            "Attributes": {
                "id": "m_ddb_1",
                "fps": Decimal("29.97"),
                "duration": Decimal("180.25"),
                "width": Decimal("1920"),
                "height": Decimal("1080"),
                "events": [{"start": Decimal("1.5"), "end": Decimal("3.0"), "winner": "Alice"}],
            }
        }

        res = repo.update_match_metadata(
            "m_ddb_1", fps=29.97, duration=180.25, width=1920, height=1080
        )

        mock_table.update_item.assert_called_once()
        kwargs = mock_table.update_item.call_args.kwargs
        self.assertEqual(kwargs["Key"], {"id": "m_ddb_1"})
        self.assertEqual(kwargs["ReturnValues"], "ALL_NEW")
        self.assertIn("#duration = :duration", kwargs["UpdateExpression"])
        self.assertEqual(kwargs["ExpressionAttributeNames"]["#duration"], "duration")
        self.assertIsInstance(kwargs["ExpressionAttributeValues"][":fps"], Decimal)
        self.assertIsInstance(kwargs["ExpressionAttributeValues"][":duration"], Decimal)
        self.assertEqual(res["fps"], 29.97)
        self.assertEqual(res["duration"], 180.25)
        self.assertEqual(res["width"], 1920)
        self.assertEqual(res["height"], 1080)
        self.assertEqual(res["events"][0]["start"], 1.5)

        # All-None must NOT call update_item
        mock_table.update_item.reset_mock()
        mock_table.get_item.return_value = {"Item": {"id": "m_ddb_1", "name": "Keep"}}
        noop = repo.update_match_metadata("m_ddb_1")
        mock_table.update_item.assert_not_called()
        self.assertEqual(noop["name"], "Keep")


class TestPreviewPipelineAndEndpoints(unittest.TestCase):
    def setUp(self):
        _reset_preview_and_render_state()
        self.tmpdir = tempfile.mkdtemp(prefix="tt_preview_pipeline_")
        self.test_db = SQLiteRepository(os.path.join(self.tmpdir, "test.db"))
        self.test_storage = LocalStorageProvider(base_dir=self.tmpdir)

        self.db_patcher = patch.object(main_mod, "db", self.test_db)
        self.storage_patcher = patch.object(main_mod, "storage", self.test_storage)
        self.db_patcher.start()
        self.storage_patcher.start()

        self.client = TestClient(main_mod.app)

    def tearDown(self):
        _reset_preview_and_render_state()
        self.storage_patcher.stop()
        self.db_patcher.stop()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- 1. S3 disk leak fix & local mode preservation ---
    @patch("app.main.ensure_match_previews")
    @patch("app.video_utils.extract_video_metadata")
    @patch("app.video_utils.optimize_video_for_faststart")
    def test_process_post_upload_tasks_s3_deletes_temp_files_after_previews(
        self, mock_faststart, mock_extract, mock_ensure
    ):
        """In S3 mode, downloaded local_file_path and .faststart.mp4 are deleted in finally AFTER ensure_match_previews."""
        match_id = "s3_leak_test"
        self.test_db.create_match(
            Match(id=match_id, name="S3 Leak", player1="A", player2="B", video_filename=f"admin/{match_id}.mp4").model_dump()
        )

        local_file = os.path.join(self.tmpdir, "s3_tmp", f"{match_id}.mp4")
        faststart_leftover = f"{local_file}.faststart.mp4"

        mock_s3 = MagicMock(spec=S3StorageProvider)

        def fake_download(remote_path, dst_path):
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            with open(dst_path, "wb") as f:
                f.write(b"downloaded raw video")
            with open(faststart_leftover, "wb") as f:
                f.write(b"leftover faststart temp")
            return True

        mock_s3.download_file.side_effect = fake_download
        mock_faststart.return_value = True
        mock_extract.return_value = {"fps": 60.0, "duration": 90.0, "width": 1920, "height": 1080}

        existed_during_preview = {"val": False}

        def check_file_exists_during_preview(mid, local_file_hint=None):
            existed_during_preview["val"] = os.path.exists(local_file_hint)

        mock_ensure.side_effect = check_file_exists_during_preview

        with patch.object(main_mod, "storage", mock_s3), patch.dict(os.environ, {"ENABLE_S3_FASTSTART": "true"}):
            main_mod.process_post_upload_tasks(match_id, f"uploads/admin/{match_id}.mp4", local_file)

        self.assertTrue(existed_during_preview["val"], "local_file_path must exist while ensure_match_previews runs")
        self.assertFalse(os.path.exists(local_file), "S3 temp file must be deleted in finally")
        self.assertFalse(os.path.exists(faststart_leftover), "Leftover .faststart.mp4 must be deleted in finally")

    @patch("app.main.ensure_match_previews")
    @patch("app.video_utils.extract_video_metadata")
    @patch("app.video_utils.optimize_video_for_faststart")
    def test_process_post_upload_tasks_s3_skips_raw_download_by_default(
        self, mock_faststart, mock_extract, mock_ensure
    ):
        """By default in S3 mode (ENABLE_S3_FASTSTART unset), skip multi-GB raw download and probe via presigned URL."""
        match_id = "s3_skip_download_default"
        self.test_db.create_match(
            Match(id=match_id, name="S3 Skip Download", player1="A", player2="B", video_filename=f"admin/{match_id}.mov").model_dump()
        )
        local_file = os.path.join(self.tmpdir, "s3_skip", f"{match_id}.mov")
        mock_s3 = MagicMock(spec=S3StorageProvider)
        mock_s3.get_download_url.return_value = "https://s3.example.com/uploads/admin/s3_skip_download_default.mov?sig=1"
        mock_extract.return_value = {"fps": 60.0, "duration": 1343.5, "width": 1920, "height": 1080}

        with patch.object(main_mod, "storage", mock_s3), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ENABLE_S3_FASTSTART", None)
            main_mod.process_post_upload_tasks(match_id, f"uploads/admin/{match_id}.mov", local_file)

        mock_s3.download_file.assert_not_called()
        mock_faststart.assert_not_called()
        mock_s3.get_download_url.assert_called_once_with(f"uploads/admin/{match_id}.mov", expiration=3600)
        mock_extract.assert_called_once_with("https://s3.example.com/uploads/admin/s3_skip_download_default.mov?sig=1")
        mock_ensure.assert_called_once_with(match_id, local_file_hint=None)
        updated = self.test_db.get_match(match_id)
        self.assertEqual(updated["height"], 1080)
        self.assertEqual(updated["duration"], 1343.5)

    @patch("app.main.ensure_match_previews", side_effect=RuntimeError("boom"))
    @patch("app.video_utils.extract_video_metadata", return_value={"fps": 30.0})
    @patch("app.video_utils.optimize_video_for_faststart", return_value=False)
    def test_process_post_upload_tasks_s3_deletes_temp_files_on_exception(
        self, mock_faststart, mock_extract, mock_ensure
    ):
        """Even if post-upload raises an exception, S3 temp file must still be deleted."""
        match_id = "s3_leak_exc"
        self.test_db.create_match(
            Match(id=match_id, name="S3 Exc", player1="A", player2="B").model_dump()
        )
        local_file = os.path.join(self.tmpdir, "s3_exc", f"{match_id}.mp4")

        mock_s3 = MagicMock(spec=S3StorageProvider)

        def fake_download(remote_path, dst_path):
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            with open(dst_path, "wb") as f:
                f.write(b"raw")
            return True

        mock_s3.download_file.side_effect = fake_download

        with patch.object(main_mod, "storage", mock_s3), patch.dict(os.environ, {"ENABLE_S3_FASTSTART": "true"}):
            main_mod.process_post_upload_tasks(match_id, f"uploads/{match_id}.mp4", local_file)

        self.assertFalse(os.path.exists(local_file))

    @patch("app.main.ensure_match_previews")
    @patch("app.video_utils.extract_video_metadata")
    @patch("app.video_utils.optimize_video_for_faststart", return_value=True)
    def test_process_post_upload_tasks_local_preserves_file_and_concurrent_events(
        self, mock_faststart, mock_extract, mock_ensure
    ):
        """In local mode, local_file_path must NOT be deleted and concurrent edits to events/renders must survive."""
        match_id = "local_preserve_test"
        self.test_db.create_match(
            Match(
                id=match_id,
                name="Local Mode",
                player1="Alice",
                player2="Bob",
                video_filename=f"admin/{match_id}.mp4",
                events=[Event(start=2.0, end=6.0, winner="Alice", game=1)],
                renders=[RenderJob(id="r_keep", type="highlights", status="completed", progress=100)],
            ).model_dump()
        )

        local_file = os.path.join(self.tmpdir, "uploads", "admin", f"{match_id}.mp4")
        os.makedirs(os.path.dirname(local_file), exist_ok=True)
        with open(local_file, "wb") as f:
            f.write(b"local video bytes")

        def extract_with_concurrent_edit(path):
            # Simulate a concurrent user adding a second event while ffprobe runs
            rec = self.test_db.get_match(match_id)
            rec["events"].append({"start": 10.0, "end": 14.0, "winner": "Bob", "game": 1})
            self.test_db.create_match(rec)
            return {"fps": 60.0, "duration": 200.0, "width": 1920, "height": 1080}

        mock_extract.side_effect = extract_with_concurrent_edit

        with patch.dict(os.environ, {"STORAGE_TYPE": "local"}):
            main_mod.process_post_upload_tasks(match_id, f"uploads/admin/{match_id}.mp4", local_file)

        self.assertTrue(os.path.exists(local_file), "Local storage video must NEVER be deleted")
        updated = self.test_db.get_match(match_id)
        self.assertEqual(updated["fps"], 60.0)
        self.assertEqual(updated["height"], 1080)
        self.assertEqual(len(updated["events"]), 2, "Concurrent event edit must not be overwritten")
        self.assertEqual(updated["renders"][0]["id"], "r_keep")

    # --- 2. S3 presigned URL expiration=7200 & metadata persistence in ensure_match_previews ---
    @patch("app.video_utils.generate_preview")
    @patch("app.video_utils.extract_video_metadata")
    def test_ensure_match_previews_s3_expiration_7200_and_metadata_persistence(
        self, mock_extract, mock_gen
    ):
        """Verify S3 presigned URL uses expiration=7200 and extracted metadata is persisted via update_match_metadata."""
        match_id = "s3_exp_7200"
        self.test_db.create_match(
            Match(
                id=match_id,
                name="S3 Preview",
                player1="A",
                player2="B",
                video_filename=f"admin/{match_id}.mp4",
                events=[Event(start=1.0, end=2.0, winner="A", game=1)],
            ).model_dump()
        )

        mock_s3 = MagicMock(spec=S3StorageProvider)
        mock_s3.get_download_url.return_value = "https://s3.example.com/uploads/admin/s3_exp_7200.mp4?sig=abc"
        mock_s3.upload_file.return_value = True

        mock_extract.return_value = {"fps": 59.94, "duration": 400.5, "width": 3840, "height": 2160}

        def fake_gen(src, dst, target_height=720, cancel_event=None, active_process_hook=None):
            with open(dst, "wb") as f:
                f.write(b"preview bytes")
            return True

        mock_gen.side_effect = fake_gen

        with patch.object(main_mod, "storage", mock_s3):
            main_mod.ensure_match_previews(match_id)

        mock_s3.get_download_url.assert_called_once_with(
            f"uploads/admin/{match_id}.mp4", expiration=7200
        )

        updated = self.test_db.get_match(match_id)
        self.assertEqual(updated["fps"], 59.94)
        self.assertEqual(updated["duration"], 400.5)
        self.assertEqual(updated["width"], 3840)
        self.assertEqual(updated["height"], 2160)
        self.assertEqual(len(updated["events"]), 1)
        self.assertTrue(updated["preview_video_filename"].endswith(f"{match_id}_720p.mp4"))
        self.assertTrue(updated["preview_video_480p_filename"].endswith(f"{match_id}_480p.mp4"))

        # Temp preview files must be cleaned up
        self.assertFalse(os.path.exists(os.path.join(tempfile.gettempdir(), f"{match_id}_720p.mp4")))
        self.assertFalse(os.path.exists(os.path.join(tempfile.gettempdir(), f"{match_id}_480p.mp4")))

    @patch("app.video_utils.generate_preview")
    @patch("app.video_utils.extract_video_metadata", return_value={"width": 1920, "height": 1080})
    def test_ensure_match_previews_uses_local_storage_get_local_path_and_cleans_temp_on_upload_error(
        self, mock_extract, mock_gen
    ):
        """Verify local storage uses get_local_path and cleans temp preview files even if upload_file raises."""
        match_id = "local_temp_cleanup_err"
        rel_video = f"admin/{match_id}.mp4"
        full_video = os.path.join(self.tmpdir, "uploads", rel_video)
        os.makedirs(os.path.dirname(full_video), exist_ok=True)
        with open(full_video, "wb") as f:
            f.write(b"raw")

        self.test_db.create_match(
            Match(
                id=match_id,
                name="Temp Cleanup",
                player1="A",
                player2="B",
                video_filename=rel_video,
                height=1080,
            ).model_dump()
        )

        created_files = []

        def fake_gen(src, dst, target_height=720, cancel_event=None, active_process_hook=None):
            self.assertEqual(src, full_video)
            with open(dst, "wb") as f:
                f.write(b"temp preview")
            created_files.append(dst)
            return True

        mock_gen.side_effect = fake_gen

        with patch.object(self.test_storage, "upload_file", side_effect=RuntimeError("upload failed")):
            with patch.dict(os.environ, {"STORAGE_TYPE": "local"}):
                main_mod.ensure_match_previews(match_id)

        self.assertTrue(len(created_files) == 1)
        self.assertFalse(os.path.exists(created_files[0]), "Temp preview file must be deleted in finally on error")

    # --- 3. stream_match_preview missing resolution queueing ---
    def _seed_local_file(self, remote_key: str, data: bytes = b"0123456789"):
        full = os.path.join(self.tmpdir, remote_key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        return full

    @patch("app.main.enqueue_match_previews")
    def test_stream_preview_missing_480p_queues_while_serving_720p_fallback(self, mock_enqueue):
        """res=480p with only 720p present must serve 720p AND queue preview generation."""
        match_id = "missing_480_match"
        self._seed_local_file(f"uploads/admin/{match_id}.mp4", b"ORIGINAL")
        self._seed_local_file(f"previews/admin/{match_id}_720p.mp4", b"PREVIEW_720")
        self.test_db.create_match(
            Match(
                id=match_id,
                name="Missing 480p",
                player1="A",
                player2="B",
                video_filename=f"admin/{match_id}.mp4",
                preview_video_filename=f"admin/{match_id}_720p.mp4",
                preview_video_480p_filename=None,
                height=1080,
            ).model_dump()
        )

        with patch.dict(os.environ, {"STORAGE_TYPE": "local", "USE_DURABLE_WORKER": "false"}):
            resp = self.client.get(f"/api/matches/{match_id}/preview?res=480p")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"PREVIEW_720")
        mock_enqueue.assert_called_once_with(match_id)

    @patch("app.main.enqueue_match_previews")
    def test_stream_preview_missing_720p_queues_for_hd_or_unknown_height_only(self, mock_enqueue):
        """res=720p/None with only 480p queues if height > 720 or unknown, NOT if height <= 720."""
        for suffix, height, expect_queued in [
            ("hd_1080", 1080, True),
            ("unknown_h", None, True),
            ("sd_720", 720, False),
        ]:
            mock_enqueue.reset_mock()
            match_id = f"missing_720_{suffix}"
            self._seed_local_file(f"uploads/admin/{match_id}.mp4", b"ORIGINAL")
            self._seed_local_file(f"previews/admin/{match_id}_480p.mp4", b"PREVIEW_480")
            self.test_db.create_match(
                Match(
                    id=match_id,
                    name=f"Missing 720p {suffix}",
                    player1="A",
                    player2="B",
                    video_filename=f"admin/{match_id}.mp4",
                    preview_video_filename=None,
                    preview_video_480p_filename=f"admin/{match_id}_480p.mp4",
                    height=height,
                ).model_dump()
            )

            with patch.dict(os.environ, {"STORAGE_TYPE": "local", "USE_DURABLE_WORKER": "false"}):
                resp_720 = self.client.get(f"/api/matches/{match_id}/preview?res=720p")
                resp_default = self.client.get(f"/api/matches/{match_id}/preview")

            self.assertEqual(resp_720.status_code, 200)
            self.assertEqual(resp_720.content, b"PREVIEW_480")
            self.assertEqual(resp_default.status_code, 200)
            self.assertEqual(resp_default.content, b"PREVIEW_480")
            if expect_queued:
                self.assertEqual(mock_enqueue.call_count, 2)
            else:
                mock_enqueue.assert_not_called()

    @patch("app.main.enqueue_match_previews")
    def test_stream_preview_no_previews_queues_once_on_original_fallback(self, mock_enqueue):
        """When no previews exist, fallback to original queues preview generation exactly once."""
        match_id = "no_previews_yet"
        self._seed_local_file(f"uploads/admin/{match_id}.mp4", b"ORIGINAL_VIDEO")
        self.test_db.create_match(
            Match(
                id=match_id,
                name="No Previews",
                player1="A",
                player2="B",
                video_filename=f"admin/{match_id}.mp4",
                height=1080,
            ).model_dump()
        )

        with patch.dict(os.environ, {"STORAGE_TYPE": "local", "USE_DURABLE_WORKER": "false"}):
            resp = self.client.get(f"/api/matches/{match_id}/preview?res=480p")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"ORIGINAL_VIDEO")
        mock_enqueue.assert_called_once_with(match_id)

    # --- 4. delete_match cleans up previews and all renders ---
    def test_delete_match_removes_previews_and_all_renders_without_duplicates(self):
        """delete_match must delete raw video, 720p preview, 480p preview, rendered_video_filename, and all match.renders."""
        match_id = "delete_all_assets"
        self.test_db.create_match(
            Match(
                id=match_id,
                name="Delete All",
                player1="A",
                player2="B",
                video_filename=f"admin/{match_id}.mp4",
                preview_video_filename=f"admin/{match_id}_720p.mp4",
                preview_video_480p_filename=f"admin/{match_id}_480p.mp4",
                rendered_video_filename="render_1.mp4",
                renders=[
                    RenderJob(id="r1", type="highlights", filename="render_1.mp4", status="completed"),
                    RenderJob(id="r2", type="full_match", filename="render_2.mp4", status="completed"),
                    RenderJob(id="r3", type="highlights", filename=None, status="failed"),
                ],
            ).model_dump()
        )

        deleted_keys = []
        with patch.object(self.test_storage, "delete_file", side_effect=lambda k: deleted_keys.append(k) or True):
            resp = self.client.delete(f"/api/matches/{match_id}")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            set(deleted_keys),
            {
                f"uploads/admin/{match_id}.mp4",
                f"previews/admin/{match_id}_720p.mp4",
                f"previews/admin/{match_id}_480p.mp4",
                "renders/render_1.mp4",
                "renders/render_2.mp4",
            },
        )
        # Ensure render_1.mp4 was NOT deleted twice
        self.assertEqual(deleted_keys.count("renders/render_1.mp4"), 1)

    # --- 5. FIFO preview queue, render preemption, resume, and startup cleanup ---
    def test_preview_queue_deduplicates_and_runs_fifo(self):
        """Multiple preview requests must queue in FIFO order without silent drops and deduplicate duplicates."""
        order = []
        gate = threading.Event()
        done_all = threading.Event()

        def fake_run(match_id, local_file_hint=None):
            gate.wait(timeout=3.0)
            order.append(match_id)
            if len(order) == 3:
                done_all.set()
            return "completed"

        with patch.object(main_mod, "_run_match_previews", side_effect=fake_run):
            self.assertTrue(main_mod.enqueue_match_previews("m1"))
            self.assertFalse(main_mod.enqueue_match_previews("m1"))  # deduplicated
            self.assertTrue(main_mod.enqueue_match_previews("m2"))
            self.assertTrue(main_mod.enqueue_match_previews("m3"))
            self.assertFalse(main_mod.enqueue_match_previews("m2"))  # deduplicated
            gate.set()
            self.assertTrue(done_all.wait(timeout=5.0), f"Expected all 3 matches processed, got {order}")

        self.assertEqual(order, ["m1", "m2", "m3"])

    @patch("app.video_utils.generate_preview")
    def test_render_preempts_active_preview_and_resumes_after_render_finishes(self, mock_gen):
        """Starting a render preempts active preview FFmpeg; finishing render automatically resumes preview."""
        match_id = "preempt_resume_match"
        rel_video = f"admin/{match_id}.mp4"
        self._seed_local_file(f"uploads/{rel_video}", b"raw")
        self.test_db.create_match(
            Match(
                id=match_id,
                name="Preempt Match",
                player1="A",
                player2="B",
                video_filename=rel_video,
                height=1080,
                events=[Event(start=1.0, end=2.0, winner="A", game=1, isHighlight=True)],
                renders=[
                    RenderJob(
                        id="render_preempt_1",
                        type="highlights",
                        options=RenderOptions(highlights_only=True),
                        status="rendering",
                    )
                ],
            ).model_dump()
        )

        preview_started = threading.Event()
        preview_completed = threading.Event()
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        attempts = {"count": 0}

        def fake_generate(src, dst, target_height=720, cancel_event=None, active_process_hook=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                if active_process_hook:
                    active_process_hook(fake_proc)
                preview_started.set()
                # Wait for preemption signal from render start
                cancelled = cancel_event.wait(timeout=5.0)
                if active_process_hook:
                    active_process_hook(None)
                return not cancelled
            else:
                with open(dst, "wb") as f:
                    f.write(b"resumed preview")
                if target_height == 480:
                    preview_completed.set()
                return True

        mock_gen.side_effect = fake_generate

        with patch.dict(os.environ, {"STORAGE_TYPE": "local"}):
            main_mod.enqueue_match_previews(match_id)
            self.assertTrue(preview_started.wait(timeout=5.0), "Preview worker did not start")

            # Run a render job (fails quickly during ffprobe mock, exercising both start hook and finally idle hook)
            with patch("subprocess.run", side_effect=RuntimeError("fast render end")):
                render_adapter_mod.execute_render_job(
                    match_id, "render_preempt_1", self.test_db, self.test_storage
                )

            # Active preview process must have been terminated on render start
            fake_proc.terminate.assert_called()

            # Preview worker must automatically resume after render finishes and complete both 720p & 480p
            self.assertTrue(
                preview_completed.wait(timeout=5.0),
                "Preempted preview did not resume after render completed",
            )

        # Wait briefly for DB update after 480p finishes
        deadline = time.time() + 3.0
        updated = None
        while time.time() < deadline:
            updated = self.test_db.get_match(match_id)
            if updated and updated.get("preview_video_480p_filename"):
                break
            time.sleep(0.05)

        self.assertIsNotNone(updated.get("preview_video_filename"))
        self.assertIsNotNone(updated.get("preview_video_480p_filename"))
        self.assertFalse(render_adapter_mod.has_active_renders())

    @patch("app.video_utils.generate_preview")
    def test_preempted_preview_still_requeues_when_render_finishes_before_generate_returns(self, mock_gen):
        """Regression test for race: render finishes & calls resume_preview_worker() while generate_preview is still tearing down."""
        match_id = "preempt_fast_render_race"
        rel_video = f"admin/{match_id}.mp4"
        self._seed_local_file(f"uploads/{rel_video}", b"raw")
        self.test_db.create_match(
            Match(
                id=match_id,
                name="Fast Render Race",
                player1="A",
                player2="B",
                video_filename=rel_video,
                height=1080,
            ).model_dump()
        )

        in_generate = threading.Event()
        render_finished = threading.Event()

        def fake_generate(src, dst, target_height=720, cancel_event=None, active_process_hook=None):
            in_generate.set()
            # Wait until render has BOTH preempted AND already finished/called resume_preview_worker()
            render_finished.wait(timeout=5.0)
            self.assertTrue(cancel_event.is_set(), "Per-run cancel_event must remain set even after render resumes worker")
            return False

        mock_gen.side_effect = fake_generate

        result_holder = {}

        def run_preview():
            with patch.dict(os.environ, {"STORAGE_TYPE": "local"}):
                result_holder["status"] = main_mod._run_match_previews(match_id)

        t = threading.Thread(target=run_preview)
        t.start()
        self.assertTrue(in_generate.wait(timeout=5.0))

        # Simulate fast render start -> preempt -> render finish -> resume_preview_worker
        main_mod.preempt_active_preview()
        main_mod.resume_preview_worker()
        render_finished.set()

        t.join(timeout=5.0)
        self.assertEqual(result_holder.get("status"), "preempted")

    def test_render_idle_hook_only_fires_when_all_renders_complete(self):
        """If two renders overlap, idle hook must NOT fire until the second render finishes."""
        idle_calls = []
        render_adapter_mod.register_render_lifecycle_hooks(on_idle=lambda: idle_calls.append(1))
        try:
            match_id = "multi_render_match"
            self.test_db.create_match(
                Match(
                    id=match_id,
                    name="Multi Render",
                    player1="A",
                    player2="B",
                    video_filename="admin/m.mp4",
                    events=[Event(start=0.0, end=2.0, winner="A", game=1, isHighlight=True)],
                    renders=[
                        RenderJob(id="r_a", type="highlights", options=RenderOptions(highlights_only=True)),
                    ],
                ).model_dump()
            )
            # Pretend another render r_b is still active
            with render_adapter_mod._render_state_lock:
                render_adapter_mod.ACTIVE_RENDER_JOBS.add("r_b")

            with patch("subprocess.run", side_effect=RuntimeError("end r_a")):
                render_adapter_mod.execute_render_job(match_id, "r_a", self.test_db, self.test_storage)

            self.assertEqual(idle_calls, [], "Idle hook must not fire while r_b is still active")
            self.assertTrue(render_adapter_mod.has_active_renders())
        finally:
            with render_adapter_mod._render_state_lock:
                render_adapter_mod.ACTIVE_RENDER_JOBS.clear()
                render_adapter_mod._on_renders_idle_hooks[:] = [
                    h for h in render_adapter_mod._on_renders_idle_hooks if h is main_mod.resume_preview_worker
                ]

    def test_cleanup_stale_preview_temp_files(self):
        """Startup cleanup removes *_720p.mp4 and *_480p.mp4 files and keeps unrelated files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            stale_720 = os.path.join(tmpdir, "abc123_720p.mp4")
            stale_480 = os.path.join(tmpdir, "xyz789_480p.mp4")
            keep_other = os.path.join(tmpdir, "keep_me.mp4")
            keep_txt = os.path.join(tmpdir, "notes.txt")
            for p in (stale_720, stale_480, keep_other, keep_txt):
                with open(p, "wb") as f:
                    f.write(b"data")

            removed = main_mod.cleanup_stale_preview_temp_files(temp_dir=tmpdir)
            self.assertEqual(removed, 2)
            self.assertFalse(os.path.exists(stale_720))
            self.assertFalse(os.path.exists(stale_480))
            self.assertTrue(os.path.exists(keep_other))
            self.assertTrue(os.path.exists(keep_txt))


if __name__ == "__main__":
    unittest.main()
