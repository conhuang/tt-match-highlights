import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.append(ROOT_DIR)

os.environ.setdefault("DB_TYPE", "local")
os.environ.setdefault("STORAGE_TYPE", "local")

from fastapi.testclient import TestClient

import app.main as main_mod
from app.database import SQLiteRepository
from app.models import Match
from app.storage import LocalStorageProvider, S3StorageProvider
from app.video_utils import generate_frame_thumbnail, extract_video_metadata


class TestSecurityAndThumbnails(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.test_db = SQLiteRepository(db_path=os.path.join(self.tmpdir.name, "metadata.db"))
        self.test_storage = LocalStorageProvider(base_dir=self.tmpdir.name)
        self.orig_db = main_mod.db
        self.orig_storage = main_mod.storage
        main_mod.db = self.test_db
        main_mod.storage = self.test_storage
        self.client = TestClient(main_mod.app)

    def tearDown(self):
        main_mod.db = self.orig_db
        main_mod.storage = self.orig_storage
        self.tmpdir.cleanup()

    def _create_match(self, match_id="m1", owner="alice@example.com", **extra):
        data = Match(
            id=match_id,
            name="Test Match",
            player1="Alice",
            player2="Bob",
            owner_username=owner,
            owner_id=owner,
            **extra,
        ).model_dump()
        self.test_db.create_match(data)
        return data

    def test_thumbnail_s3_streams_presigned_url_without_download(self):
        self._create_match("thumb_m1", video_filename="alice@example.com/thumb_m1.mp4")
        mock_s3 = MagicMock(spec=S3StorageProvider)
        mock_s3.get_download_url.return_value = "https://s3.example.com/uploads/alice/thumb_m1.mp4?sig=1"
        main_mod.storage = mock_s3

        thumb_cache = os.path.join(tempfile.gettempdir(), "tt_thumbs", "thumb_m1_150.jpg")
        if os.path.exists(thumb_cache):
            os.remove(thumb_cache)

        def fake_thumb(source, output_path, timestamp=0.0):
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            with open(output_path, "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")
            return True

        try:
            with patch("app.video_utils.generate_frame_thumbnail", side_effect=fake_thumb) as mock_gen:
                res = self.client.get("/api/matches/thumb_m1/thumbnail?time=1.5")

            self.assertEqual(res.status_code, 200)
            mock_s3.download_file.assert_not_called()
            mock_s3.get_download_url.assert_called_once_with(
                "uploads/alice@example.com/thumb_m1.mp4", expiration=600
            )
            mock_gen.assert_called_once_with(
                "https://s3.example.com/uploads/alice/thumb_m1.mp4?sig=1",
                thumb_cache,
                timestamp=1.5,
            )
        finally:
            if os.path.exists(thumb_cache):
                os.remove(thumb_cache)

    @patch("app.video_utils.subprocess.run")
    def test_generate_frame_thumbnail_url_flags_and_timeout(self, mock_run):
        out_path = os.path.join(self.tmpdir.name, "frame.jpg")

        def fake_run(cmd, **kwargs):
            with open(out_path, "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")
            return MagicMock(returncode=0)

        mock_run.side_effect = fake_run
        ok = generate_frame_thumbnail("https://example.com/v.mp4", out_path, timestamp=4.2)
        self.assertTrue(ok)
        cmd = mock_run.call_args.args[0]
        self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 30)
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertIn("-reconnect", cmd)

    @patch("app.video_utils.subprocess.run")
    def test_extract_video_metadata_passes_timeout(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"streams": [{"r_frame_rate": "30/1", "duration": "12.5", "width": 1280, "height": 720}]}',
        )
        meta = extract_video_metadata("https://example.com/v.mp4")
        self.assertEqual(meta["height"], 720)
        self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 60)

    def test_abort_multipart_requires_auth_and_owner(self):
        self._create_match("abort_m1", owner="alice@example.com")

        # 401 when auth enabled and no token
        with patch.dict(os.environ, {"DISABLE_AUTH": "false", "ALLOWED_BETA_EMAILS": "alice@example.com,bob@example.com"}):
            res_unauth = self.client.post(
                "/api/matches/abort_m1/upload/abort?upload_id=u1&original_filename=match.mp4"
            )
            self.assertEqual(res_unauth.status_code, 401)

        # 403 when authenticated as non-owner
        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "bob@example.com",
            "sub": "bob",
            "authenticated": True,
        }
        try:
            res_forbidden = self.client.post(
                "/api/matches/abort_m1/upload/abort?upload_id=u1&original_filename=match.mp4"
            )
            self.assertEqual(res_forbidden.status_code, 403)

            res_missing = self.client.post(
                "/api/matches/does_not_exist/upload/abort?upload_id=u1&original_filename=match.mp4"
            )
            self.assertEqual(res_missing.status_code, 404)

            # 400 on invalid extension for owner
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "alice@example.com",
                "sub": "alice",
                "authenticated": True,
            }
            res_bad_ext = self.client.post(
                "/api/matches/abort_m1/upload/abort?upload_id=u1&original_filename=evil.exe"
            )
            self.assertEqual(res_bad_ext.status_code, 400)
        finally:
            main_mod.app.dependency_overrides.clear()

    def test_list_parts_requires_match_ownership_and_valid_extension(self):
        self._create_match("parts_m1", owner="alice@example.com")

        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "bob@example.com",
            "sub": "bob",
            "authenticated": True,
        }
        try:
            res_403 = self.client.get(
                "/api/matches/parts_m1/upload/parts?upload_id=u1&original_filename=match.mp4"
            )
            self.assertEqual(res_403.status_code, 403)

            res_404 = self.client.get(
                "/api/matches/missing_match/upload/parts?upload_id=u1&original_filename=match.mp4"
            )
            self.assertEqual(res_404.status_code, 404)

            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "alice@example.com",
                "sub": "alice",
                "authenticated": True,
            }
            res_400 = self.client.get(
                "/api/matches/parts_m1/upload/parts?upload_id=u1&original_filename=bad.sh"
            )
            self.assertEqual(res_400.status_code, 400)
        finally:
            main_mod.app.dependency_overrides.clear()

    def test_complete_multipart_rejects_disallowed_extension(self):
        self._create_match("comp_m1", owner="alice@example.com")
        res = self.client.post(
            "/api/matches/comp_m1/upload/complete",
            json={
                "upload_id": "u1",
                "parts": [{"PartNumber": 1, "ETag": "e1"}],
                "original_filename": "payload.exe",
            },
        )
        self.assertEqual(res.status_code, 400)

    def test_preview_480p_skips_enqueue_when_source_is_already_480p_or_smaller(self):
        self._create_match("small_m1", video_filename="alice@example.com/small_m1.mp4", height=480)
        local_video = os.path.join(self.tmpdir.name, "uploads", "alice@example.com", "small_m1.mp4")
        os.makedirs(os.path.dirname(local_video), exist_ok=True)
        with open(local_video, "wb") as f:
            f.write(b"fakevideo")

        with patch("app.main.enqueue_match_previews") as mock_enqueue:
            res = self.client.get("/api/matches/small_m1/preview?res=480p")
            self.assertEqual(res.status_code, 200)
            mock_enqueue.assert_not_called()

    def test_serve_spa_frontend_escapes_google_client_id_with_json_dumps(self):
        malicious_id = "abc';alert(1);//"
        with patch.dict(os.environ, {"GOOGLE_CLIENT_ID": malicious_id}):
            res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn('window.GOOGLE_CLIENT_ID = "abc\';alert(1);//";', res.text)
        self.assertNotIn("window.GOOGLE_CLIENT_ID = '", res.text)


if __name__ == "__main__":
    unittest.main()
