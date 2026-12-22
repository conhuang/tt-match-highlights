import unittest
from unittest.mock import MagicMock, patch
import sys
import os

# Add src and root to sys.path
ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.append(ROOT_DIR)

os.environ["DB_TYPE"] = "local"
os.environ["STORAGE_TYPE"] = "local"
os.environ["LOCAL_STORAGE_DIR"] = "storage_test_bg"
os.environ["SQLITE_DB_PATH"] = "storage_test_bg/metadata.db"

from app.main import process_post_upload_tasks, complete_multipart, MultipartComplete, db
from app.models import Match


class TestBackgroundPostProcessing(unittest.TestCase):
    def setUp(self):
        os.makedirs("storage_test_bg", exist_ok=True)
        db._init_db()
        self.match_id = "test_bg_match_123"
        # Seed a match in db
        self.match = Match(
            id=self.match_id,
            name="Background Task Match Test",
            player1="Player 1",
            player2="Player 2"
        )
        db.create_match(self.match.model_dump())

    def tearDown(self):
        if os.path.exists("storage_test_bg"):
            import shutil
            shutil.rmtree("storage_test_bg")

    @patch("app.video_utils.extract_video_metadata")
    @patch("app.video_utils.optimize_video_for_faststart")
    def test_process_post_upload_tasks_updates_metadata(self, mock_faststart, mock_extract):
        """Verify process_post_upload_tasks runs faststart, extracts metadata, and updates DB."""
        mock_faststart.return_value = True
        mock_extract.return_value = {
            "fps": 60.0,
            "duration": 120.5,
            "width": 1920,
            "height": 1080
        }

        # Create dummy file
        local_path = os.path.join("storage_test_bg", "uploads", f"{self.match_id}.mp4")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(b"dummy video content")

        # Run background task
        process_post_upload_tasks(
            match_id=self.match_id,
            remote_path=f"uploads/{self.match_id}.mp4",
            local_file_path=local_path
        )

        # Verify faststart and extract_video_metadata were called
        mock_faststart.assert_called_once_with(local_path)
        mock_extract.assert_called_once_with(local_path)

        # Verify DB record was updated with metadata
        updated_record = db.get_match(self.match_id)
        self.assertEqual(updated_record["fps"], 60.0)
        self.assertEqual(updated_record["duration"], 120.5)
        self.assertEqual(updated_record["width"], 1920)
        self.assertEqual(updated_record["height"], 1080)

    @patch("app.main.storage")
    def test_complete_multipart_queues_background_task(self, mock_storage):
        """Verify complete_multipart schedules post-processing on background_tasks."""
        mock_storage.complete_multipart_upload.return_value = True
        mock_storage.base_dir = "storage_test_bg"

        mock_bg_tasks = MagicMock()

        complete_data = MultipartComplete(
            upload_id="mock_upload_id",
            original_filename="sample.mp4",
            parts=[{"PartNumber": 1, "ETag": "etag1"}]
        )

        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "false"}):
            response = complete_multipart(
                match_id=self.match_id,
                complete_data=complete_data,
                background_tasks=mock_bg_tasks
            )

        self.assertEqual(response["status"], "upload_successful")
        self.assertEqual(response["video_filename"], f"admin/{self.match_id}.mp4")

        # Verify background_tasks.add_task was called with process_post_upload_tasks
        mock_bg_tasks.add_task.assert_called_once()
        args = mock_bg_tasks.add_task.call_args[0]
        self.assertEqual(args[0], process_post_upload_tasks)
        self.assertEqual(args[1], self.match_id)

    @patch("app.main.storage")
    @patch("app.video_utils.generate_preview")
    def test_ensure_match_previews_persists_480p_even_if_720p_fails(self, mock_gen, mock_storage):
        """Verify 480p preview is persisted even if 720p transcoding fails."""
        from app.main import ensure_match_previews

        # Seed match with 1080p video and no previews
        m = self.match.model_dump()
        m["video_filename"] = f"admin/{self.match_id}.mov"
        m["height"] = 1080
        db.create_match(m)

        local_src = os.path.join("storage_test_bg", "uploads", f"admin/{self.match_id}.mov")
        os.makedirs(os.path.dirname(local_src), exist_ok=True)
        with open(local_src, "wb") as f:
            f.write(b"dummy")

        def fake_gen(src, out_path, target_height=720, cancel_event=None, active_process_hook=None):
            if target_height == 480:
                with open(out_path, "wb") as f:
                    f.write(b"fake480")
                return True
            return False  # 720p fails

        mock_gen.side_effect = fake_gen
        mock_storage.upload_file.return_value = True

        ensure_match_previews(self.match_id, local_file_hint=local_src)

        updated = db.get_match(self.match_id)
        self.assertEqual(updated["preview_video_480p_filename"], f"admin/{self.match_id}_480p.mp4")
        self.assertIsNone(updated["preview_video_filename"])

    @patch("app.main.storage")
    @patch("app.video_utils.generate_preview")
    def test_ensure_match_previews_invalidates_s3_cache_after_720p_failure(self, mock_gen, mock_storage):
        """Verify S3 URL cache is invalidated and refreshed for 480p when 720p transcode fails."""
        from app.main import ensure_match_previews

        m = self.match.model_dump()
        m["video_filename"] = f"admin/{self.match_id}.mov"
        m["height"] = 1080
        db.create_match(m)

        mock_storage.get_download_url.side_effect = [
            "https://s3.example.com/first-url",
            "https://s3.example.com/refreshed-url",
        ]
        mock_storage.upload_file.return_value = True

        seen_inputs = []

        def fake_gen(src, out_path, target_height=720, cancel_event=None, active_process_hook=None):
            seen_inputs.append((target_height, src))
            if target_height == 480:
                with open(out_path, "wb") as f:
                    f.write(b"fake480")
                return True
            return False

        mock_gen.side_effect = fake_gen

        with patch.dict(os.environ, {"STORAGE_TYPE": "s3"}):
            ensure_match_previews(self.match_id)

        mock_storage.invalidate_url_cache.assert_called_once_with(f"uploads/admin/{self.match_id}.mov")
        self.assertEqual(seen_inputs, [
            (720, "https://s3.example.com/first-url"),
            (480, "https://s3.example.com/refreshed-url"),
        ])

    @patch("app.main.storage")
    @patch("app.video_utils.generate_preview")
    def test_ensure_match_previews_skips_db_update_when_upload_returns_false(self, mock_gen, mock_storage):
        """Verify failed storage.upload_file does not persist broken preview filenames to DB."""
        from app.main import ensure_match_previews

        m = self.match.model_dump()
        m["video_filename"] = f"admin/{self.match_id}.mov"
        m["height"] = 1080
        db.create_match(m)

        local_src = os.path.join("storage_test_bg", "uploads", f"admin/{self.match_id}.mov")
        os.makedirs(os.path.dirname(local_src), exist_ok=True)
        with open(local_src, "wb") as f:
            f.write(b"dummy")

        def fake_gen(src, out_path, target_height=720, cancel_event=None, active_process_hook=None):
            with open(out_path, "wb") as f:
                f.write(b"fake")
            return True

        mock_gen.side_effect = fake_gen
        mock_storage.upload_file.return_value = False

        ensure_match_previews(self.match_id, local_file_hint=local_src)

        updated = db.get_match(self.match_id)
        self.assertIsNone(updated["preview_video_filename"])
        self.assertIsNone(updated["preview_video_480p_filename"])

    @patch("app.main.ensure_match_previews")
    @patch("app.video_utils.extract_video_metadata")
    @patch("app.video_utils.optimize_video_for_faststart")
    @patch("app.main.storage")
    def test_process_post_upload_tasks_cleans_up_s3_temp_file(self, mock_storage, mock_faststart, mock_extract, _mock_previews):
        """Verify downloaded S3 temp file is deleted in finally block when ENABLE_S3_FASTSTART=true."""
        temp_local = os.path.join("storage_test_bg", "uploads", f"temp_{self.match_id}.mov")
        os.makedirs(os.path.dirname(temp_local), exist_ok=True)

        def fake_download(_remote, local_dest):
            with open(local_dest, "wb") as f:
                f.write(b"downloaded from s3")
            return True

        mock_storage.download_file.side_effect = fake_download
        mock_faststart.return_value = False
        mock_extract.return_value = {"fps": 30.0, "duration": 10.0, "width": 1920, "height": 1080}

        with patch.dict(os.environ, {"STORAGE_TYPE": "s3", "ENABLE_S3_FASTSTART": "true"}):
            process_post_upload_tasks(
                match_id=self.match_id,
                remote_path=f"uploads/admin/{self.match_id}.mov",
                local_file_path=temp_local,
            )

        self.assertFalse(os.path.exists(temp_local))


if __name__ == "__main__":
    unittest.main()
