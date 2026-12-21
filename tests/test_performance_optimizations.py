import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ["DB_TYPE"] = "local"
os.environ["STORAGE_TYPE"] = "local"
os.environ["LOCAL_STORAGE_DIR"] = "storage_test_perf"
os.environ["SQLITE_DB_PATH"] = "storage_test_perf/metadata.db"

from fastapi.testclient import TestClient

from app.database import DynamoDBRepository, SQLiteRepository
from app.job_queue import (
    acquire_render_slot,
    get_ffmpeg_thread_count,
    is_render_active,
    release_render_slot,
)
from app.main import app, db
from app.models import Match, RenderJob, RenderOptions
from app.render_adapter import (
    build_ffmpeg_clip_cmd,
    execute_render_job,
    should_cache_s3_source_locally,
)
from app.storage import S3StorageProvider


class TestS3PresignedUrlCache(unittest.TestCase):
    @patch("boto3.client")
    def test_presigned_url_cached_until_refresh_or_invalidation(self, mock_boto3):
        mock_client = MagicMock()
        counter = {"n": 0}

        def gen_url(*args, **kwargs):
            counter["n"] += 1
            return f"https://bucket.s3.amazonaws.com/{kwargs['Params']['Key']}?sig={counter['n']}"

        mock_client.generate_presigned_url.side_effect = gen_url
        mock_boto3.return_value = mock_client

        provider = S3StorageProvider(bucket_name="test-bucket")

        url1 = provider.get_download_url("uploads/m1.mp4", expiration=3600)
        url2 = provider.get_download_url("uploads/m1.mp4", expiration=3600)
        self.assertEqual(url1, url2)
        self.assertEqual(mock_client.generate_presigned_url.call_count, 1)

        # force_refresh bypasses cache and returns fresh signature
        url3 = provider.get_download_url("uploads/m1.mp4", expiration=3600, force_refresh=True)
        self.assertNotEqual(url1, url3)
        self.assertEqual(mock_client.generate_presigned_url.call_count, 2)

        # Subsequent call reuses the newly cached URL
        url4 = provider.get_download_url("uploads/m1.mp4", expiration=3600)
        self.assertEqual(url3, url4)
        self.assertEqual(mock_client.generate_presigned_url.call_count, 2)

        # Invalidation forces re-signing on next call
        provider.invalidate_url_cache("uploads/m1.mp4")
        url5 = provider.get_download_url("uploads/m1.mp4", expiration=3600)
        self.assertNotEqual(url4, url5)
        self.assertEqual(mock_client.generate_presigned_url.call_count, 3)

    @patch("boto3.client")
    def test_mutations_invalidate_url_cache(self, mock_boto3):
        mock_client = MagicMock()
        counter = {"n": 0}

        def gen_url(*args, **kwargs):
            counter["n"] += 1
            return f"https://bucket.s3.amazonaws.com/key?sig={counter['n']}"

        mock_client.generate_presigned_url.side_effect = gen_url
        mock_boto3.return_value = mock_client

        provider = S3StorageProvider(bucket_name="test-bucket")

        u1 = provider.get_download_url("uploads/m2.mp4")
        provider.upload_file("/tmp/a.mp4", "uploads/m2.mp4")
        u2 = provider.get_download_url("uploads/m2.mp4")
        self.assertNotEqual(u1, u2)

        provider.delete_file("uploads/m2.mp4")
        u3 = provider.get_download_url("uploads/m2.mp4")
        self.assertNotEqual(u2, u3)

    @patch("boto3.client")
    def test_presigned_url_refreshes_after_expiry_window(self, mock_boto3):
        mock_client = MagicMock()
        mock_client.generate_presigned_url.side_effect = [
            "https://bucket.s3.amazonaws.com/k?sig=1",
            "https://bucket.s3.amazonaws.com/k?sig=2",
        ]
        mock_boto3.return_value = mock_client

        provider = S3StorageProvider(bucket_name="test-bucket")
        with patch("app.storage.time.monotonic", side_effect=[1000.0, 2000.0, 4400.0, 4400.0]):
            u1 = provider.get_download_url("uploads/k.mp4", expiration=3600)
            u2 = provider.get_download_url("uploads/k.mp4", expiration=3600)
            u3 = provider.get_download_url("uploads/k.mp4", expiration=3600)

        self.assertEqual(u1, u2)
        self.assertNotEqual(u2, u3)
        self.assertEqual(mock_client.generate_presigned_url.call_count, 2)


class TestPartialMatchUpdatesAndUrls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        os.makedirs("storage_test_perf", exist_ok=True)
        db._init_db()

    @classmethod
    def tearDownClass(cls):
        if os.path.exists("storage_test_perf"):
            import shutil
            shutil.rmtree("storage_test_perf")

    def test_patch_skips_url_signing_and_preserves_renders_and_previews(self):
        match_id = "perf_patch_match_1"
        seed = Match(
            id=match_id,
            name="Patch Perf Test",
            player1="Alice",
            player2="Bob",
            video_filename=f"{match_id}.mp4",
            preview_video_filename=f"{match_id}_720p.mp4",
            preview_video_480p_filename=f"{match_id}_480p.mp4",
            renders=[
                RenderJob(
                    id="r1",
                    type="highlights",
                    filename="r1.mp4",
                    status="completed",
                    progress=100,
                    stage="Complete",
                )
            ],
        )
        db.create_match(seed.model_dump())

        try:
            with patch.dict(os.environ, {"STORAGE_TYPE": "s3"}), patch("app.main.storage") as mock_storage:
                mock_storage.get_download_url.return_value = "https://s3.example.com/signed"

                # PATCH defaults to include_urls=false -> zero S3 signing calls
                patch_res = self.client.patch(
                    f"/api/matches/{match_id}",
                    json={"events": [{"start": 1.0, "end": 4.0, "winner": "Alice", "isHighlight": True}]},
                )
                self.assertEqual(patch_res.status_code, 200)
                body = patch_res.json()
                self.assertEqual(len(body["events"]), 1)
                self.assertIsNone(body.get("video_url"))
                self.assertIsNone(body.get("preview_resolutions"))
                self.assertIn("stats", body)
                mock_storage.get_download_url.assert_not_called()

                # Verify renders and previews in DB were untouched
                saved = db.get_match(match_id)
                self.assertEqual(saved["preview_video_filename"], f"{match_id}_720p.mp4")
                self.assertEqual(len(saved["renders"]), 1)
                self.assertEqual(saved["renders"][0]["id"], "r1")

                # GET with refresh_urls=true invalidates cache before signing
                get_res = self.client.get(f"/api/matches/{match_id}?refresh_urls=true")
                self.assertEqual(get_res.status_code, 200)
                self.assertTrue(mock_storage.invalidate_url_cache.called)
                self.assertTrue(mock_storage.get_download_url.called)
        finally:
            db.delete_match(match_id)

    def test_dynamodb_update_match_fields_uses_safe_aliases(self):
        repo = DynamoDBRepository.__new__(DynamoDBRepository)
        repo.table = MagicMock()
        repo.table.update_item.return_value = {"Attributes": {"id": "m1", "name": "New Name", "duration": 90}}

        res = repo.update_match_fields("m1", {"name": "New Name", "duration": 90.5, "ignored_field": "x"})
        self.assertEqual(res["name"], "New Name")

        kwargs = repo.table.update_item.call_args.kwargs
        self.assertIn("ExpressionAttributeNames", kwargs)
        self.assertIn("name", kwargs["ExpressionAttributeNames"].values())
        self.assertIn("duration", kwargs["ExpressionAttributeNames"].values())
        self.assertNotIn("ignored_field", kwargs["ExpressionAttributeNames"].values())


class TestJobQueueAndS3RenderOptimization(unittest.TestCase):
    def test_render_slot_serializes_and_supports_cancel_while_queued(self):
        self.assertFalse(is_render_active())
        self.assertTrue(acquire_render_slot("job-1"))
        self.assertTrue(is_render_active())

        queued_called = threading.Event()
        cancel_flag = {"cancelled": False}
        result_holder = {}

        def waiter():
            result_holder["acquired"] = acquire_render_slot(
                "job-2",
                is_cancelled_fn=lambda: cancel_flag["cancelled"],
                on_queued_fn=queued_called.set,
                poll_interval=0.05,
            )

        t = threading.Thread(target=waiter)
        t.start()
        self.assertTrue(queued_called.wait(timeout=2.0))

        # Cancel queued job while job-1 is still holding the slot
        cancel_flag["cancelled"] = True
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertFalse(result_holder["acquired"])

        release_render_slot("job-1")
        self.assertFalse(is_render_active())

    def test_ffmpeg_thread_count_respects_env_and_cpu_headroom(self):
        with patch.dict(os.environ, {"FFMPEG_THREADS": "2"}):
            self.assertEqual(get_ffmpeg_thread_count(), 2)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FFMPEG_THREADS", None)
            with patch("os.cpu_count", return_value=2):
                self.assertEqual(get_ffmpeg_thread_count(), 1)
            with patch("os.cpu_count", return_value=4):
                self.assertEqual(get_ffmpeg_thread_count(), 3)

    def test_build_ffmpeg_clip_cmd_adds_http_keepalive_only_for_remote_urls(self):
        remote_cmd = build_ffmpeg_clip_cmd(
            start_time=1.0,
            end_time=5.0,
            video_input_source="https://bucket.s3.amazonaws.com/video.mp4?sig=1",
            overlay_path=None,
            width=1920,
            height=1080,
            encoder="libx264",
            encoder_opts=["-preset", "superfast"],
            color_primaries="bt709",
            color_trc="bt709",
            color_space="bt709",
            output_fps="30",
            output_path="/tmp/out.mp4",
        )
        self.assertIn("-multiple_requests", remote_cmd)
        self.assertIn("-reconnect", remote_cmd)

        local_cmd = build_ffmpeg_clip_cmd(
            start_time=1.0,
            end_time=5.0,
            video_input_source="/tmp/local.mp4",
            overlay_path=None,
            width=1920,
            height=1080,
            encoder="libx264",
            encoder_opts=["-preset", "superfast"],
            color_primaries="bt709",
            color_trc="bt709",
            color_space="bt709",
            output_fps="30",
            output_path="/tmp/out.mp4",
        )
        self.assertNotIn("-multiple_requests", local_cmd)
        self.assertNotIn("-reconnect", local_cmd)

    def test_should_cache_s3_source_locally_thresholds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Too few clips -> stream directly
            self.assertFalse(should_cache_s3_source_locally(5, 100 * 1024 * 1024, tmpdir))

            # High clip count + small file + ample free disk -> cache locally
            fake_usage = MagicMock(free=10 * 1024 * 1024 * 1024)
            with patch("shutil.disk_usage", return_value=fake_usage):
                self.assertTrue(should_cache_s3_source_locally(25, 200 * 1024 * 1024, tmpdir))

            # Insufficient free disk -> fall back to S3 streaming
            tight_usage = MagicMock(free=100 * 1024 * 1024)
            with patch("shutil.disk_usage", return_value=tight_usage):
                self.assertFalse(should_cache_s3_source_locally(25, 200 * 1024 * 1024, tmpdir))

    @patch("subprocess.Popen")
    @patch("subprocess.run")
    def test_high_rally_s3_render_caches_source_locally_once(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"streams": [{"r_frame_rate": "30/1", "width": 1280, "height": 720}]}',
        )
        def fake_popen(cmd, *args, **kwargs):
            if cmd and cmd[0] == "ffmpeg":
                out_path = cmd[-1]
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"fake mp4 segment")
            proc = MagicMock()
            proc.pid = 12345
            proc.wait.return_value = 0
            return proc

        mock_popen.side_effect = fake_popen

        match_id = "high_rally_s3_match"
        render_id = "high_rally_render_1"
        many_events = [
            {"start": float(i * 5), "end": float(i * 5 + 3), "winner": "P1", "game": 1, "isHighlight": False}
            for i in range(20)
        ]
        test_match = Match(
            id=match_id,
            name="High Rally S3 Match",
            player1="P1",
            player2="P2",
            video_filename=f"{match_id}.mp4",
            events=many_events,
            renders=[
                RenderJob(
                    id=render_id,
                    type="full_match",
                    options=RenderOptions(highlights_only=False, include_scoreboard=False, include_game_cards=False),
                    status="rendering",
                )
            ],
        )

        mock_db = MagicMock()
        mock_db.get_match.return_value = test_match.model_dump()

        with tempfile.TemporaryDirectory() as tmpdir:
            mock_storage = MagicMock(spec=S3StorageProvider)
            mock_storage.bucket_name = "test-bucket"
            mock_storage.base_dir = tmpdir
            mock_storage.get_object_size.return_value = 50 * 1024 * 1024  # 50 MB

            def fake_download(remote_key, dest_path):
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                with open(dest_path, "wb") as f:
                    f.write(b"fake video bytes")
                return True

            mock_storage.download_file.side_effect = fake_download

            fake_usage = MagicMock(free=10 * 1024 * 1024 * 1024)
            with patch.dict(os.environ, {"STORAGE_TYPE": "s3"}), patch("shutil.disk_usage", return_value=fake_usage):
                execute_render_job(match_id, render_id, mock_db, mock_storage)

            # Downloaded once locally; did NOT generate presigned streaming URL
            mock_storage.download_file.assert_called_once()
            mock_storage.get_download_url.assert_not_called()

            # Verify ffmpeg received local cached file path + -threads cap
            clip_cmds = [
                call.args[0]
                for call in mock_popen.call_args_list
                if call.args[0][0] == "ffmpeg" and "-ss" in call.args[0]
            ]
            self.assertEqual(len(clip_cmds), 20)
            self.assertIn("-threads", clip_cmds[0])
            self.assertNotIn("-multiple_requests", clip_cmds[0])
            # Verify preexec_fn is NEVER passed to Popen (keeps posix_spawn safe in multi-threaded workers)
            for call in mock_popen.call_args_list:
                self.assertNotIn("preexec_fn", call.kwargs)

    def test_update_render_job_status_preserves_concurrent_event_edits(self):
        """
        Regression test: update_render_job_status must update only the 'renders' column via
        update_match_fields so concurrent event edits written after get_match are never wiped.
        """
        from app.render_adapter import update_render_job_status

        with tempfile.TemporaryDirectory() as tmpdir:
            repo = SQLiteRepository(os.path.join(tmpdir, "concurrent.db"))
            match_id = "concurrent_render_event_match"
            repo.create_match(
                Match(
                    id=match_id,
                    name="Concurrent Test",
                    player1="Alice",
                    player2="Bob",
                    events=[{"start": 1.0, "end": 3.0, "winner": "Alice", "game": 1}],
                    renders=[
                        RenderJob(
                            id="r_live",
                            type="full_match",
                            status="rendering",
                            progress=10,
                            stage="Encoding",
                        )
                    ],
                ).model_dump()
            )

            # Simulate a concurrent user autosave landing right after update_render_job_status reads the match
            orig_get = repo.get_match
            injected = {"done": False}

            def get_with_concurrent_event_write(mid):
                snapshot = orig_get(mid)
                if not injected["done"]:
                    injected["done"] = True
                    repo.update_match_events(
                        mid,
                        [
                            {"start": 1.0, "end": 3.0, "winner": "Alice", "game": 1},
                            {"start": 5.0, "end": 8.0, "winner": "Bob", "game": 1},
                        ],
                    )
                return snapshot

            with patch.object(repo, "get_match", side_effect=get_with_concurrent_event_write):
                update_render_job_status(
                    match_id,
                    "r_live",
                    repo,
                    status="rendering",
                    progress=55,
                    stage="FFmpeg Encoding (Segment 5/10)",
                )

            final = orig_get(match_id)
            self.assertEqual(final["renders"][0]["progress"], 55)
            self.assertEqual(len(final["events"]), 2)
            self.assertEqual(final["events"][1]["winner"], "Bob")

    def test_run_throttled_subprocess_uses_setpriority_without_preexec_fn(self):
        """Verify run_throttled_subprocess avoids preexec_fn and applies os.setpriority on spawned PID."""
        from app.job_queue import run_throttled_subprocess

        with patch("os.setpriority") as mock_setpriority:
            res = run_throttled_subprocess([sys.executable, "-c", "print('ok')"])
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "ok")
            if os.name == "posix":
                mock_setpriority.assert_called_once()
                prio_which, pid_arg, nice_arg = mock_setpriority.call_args.args
                self.assertEqual(prio_which, os.PRIO_PROCESS)
                self.assertIsInstance(pid_arg, int)
                self.assertGreater(pid_arg, 0)
                self.assertEqual(nice_arg, 10)


if __name__ == "__main__":
    unittest.main()
