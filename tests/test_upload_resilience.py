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

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import app.main as main_mod
from app.database import SQLiteRepository
from app.models import Match
from app.storage import LocalStorageProvider, S3StorageProvider


class TestUploadResilience(unittest.TestCase):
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
        main_mod.app.dependency_overrides.clear()
        main_mod.db = self.orig_db
        main_mod.storage = self.orig_storage
        self.tmpdir.cleanup()

    def _create_match(self, match_id="m_up_1", owner="alice@example.com", **extra):
        data = Match(
            id=match_id,
            name="Upload Match",
            player1="Alice",
            player2="Bob",
            owner_username=owner,
            owner_id=owner,
            **extra,
        ).model_dump()
        self.test_db.create_match(data)
        return data

    def test_local_and_s3_object_exists_and_6h_part_url_expiration(self):
        # LocalStorageProvider.object_exists
        self.assertFalse(self.test_storage.object_exists("uploads/missing.mp4"))
        p = os.path.join(self.tmpdir.name, "uploads", "present.mp4")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"ok")
        self.assertTrue(self.test_storage.object_exists("uploads/present.mp4"))

        # S3StorageProvider.object_exists + 6h upload part URL
        with patch("boto3.client") as mock_boto:
            mock_s3 = MagicMock()
            mock_boto.return_value = mock_s3
            s3 = S3StorageProvider(bucket_name="bkt")

            mock_s3.head_object.return_value = {"ContentLength": 123}
            self.assertTrue(s3.object_exists("uploads/a.mp4"))

            mock_s3.head_object.side_effect = ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
            )
            self.assertFalse(s3.object_exists("uploads/missing.mp4"))

            mock_s3.generate_presigned_url.return_value = "https://s3.example.com/part1"
            url = s3.generate_presigned_upload_part_url("uploads/a.mp4", "uid1", 1)
            self.assertEqual(url, "https://s3.example.com/part1")
            self.assertEqual(mock_s3.generate_presigned_url.call_args.kwargs.get("ExpiresIn"), 21600)

    def test_initialize_passes_6h_expiration_and_refresh_urls_endpoint(self):
        self._create_match("m_ref_1", owner="alice@example.com")
        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "alice@example.com",
            "sub": "alice@example.com",
            "authenticated": True,
        }

        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.initiate_multipart_upload.return_value = "uid_123"
        mock_storage.generate_presigned_upload_part_url.side_effect = (
            lambda remote_name, upload_id, part_number, expiration=21600: f"https://s3/{part_number}?exp={expiration}"
        )
        main_mod.storage = mock_storage

        res_init = self.client.post(
            "/api/matches/m_ref_1/upload/initialize",
            json={"filename": "match.mp4", "file_size": 120 * 1024 * 1024},
        )
        self.assertEqual(res_init.status_code, 200)
        self.assertEqual(len(res_init.json()["parts"]), 3)
        self.assertIn("exp=21600", res_init.json()["parts"][0]["UploadUrl"])

        # Refresh specific part numbers
        res_ref = self.client.post(
            "/api/matches/m_ref_1/upload/refresh-urls",
            json={
                "upload_id": "uid_123",
                "original_filename": "match.mp4",
                "file_size": 120 * 1024 * 1024,
                "part_numbers": [2, 3],
            },
        )
        self.assertEqual(res_ref.status_code, 200)
        self.assertEqual([p["PartNumber"] for p in res_ref.json()["parts"]], [2, 3])

        # Invalid part_numbers -> 400
        res_bad = self.client.post(
            "/api/matches/m_ref_1/upload/refresh-urls",
            json={
                "upload_id": "uid_123",
                "original_filename": "match.mp4",
                "file_size": 10 * 1024 * 1024,
                "part_numbers": [99],
            },
        )
        self.assertEqual(res_bad.status_code, 400)

        # Non-owner -> 403
        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "bob@example.com",
            "sub": "bob@example.com",
            "authenticated": True,
        }
        res_403 = self.client.post(
            "/api/matches/m_ref_1/upload/refresh-urls",
            json={
                "upload_id": "uid_123",
                "original_filename": "match.mp4",
                "file_size": 10 * 1024 * 1024,
            },
        )
        self.assertEqual(res_403.status_code, 403)

    def test_complete_multipart_idempotent_when_already_recorded(self):
        self._create_match(
            "m_idem_1",
            owner="alice@example.com",
            video_filename="alice@example.com/m_idem_1.mp4",
            original_filename="raw.mp4",
        )
        dest = os.path.join(self.tmpdir.name, "uploads", "alice@example.com", "m_idem_1.mp4")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"video-data")

        with patch.object(self.test_storage, "complete_multipart_upload") as mock_complete:
            res = self.client.post(
                "/api/matches/m_idem_1/upload/complete",
                json={
                    "upload_id": "old_uid",
                    "parts": [{"PartNumber": 1, "ETag": "e1"}],
                    "original_filename": "raw.mp4",
                },
            )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["idempotent"])
            self.assertEqual(body["status"], "upload_successful")
            mock_complete.assert_not_called()

    def test_complete_multipart_recovers_on_no_such_upload_when_object_exists(self):
        self._create_match("m_nsu_1", owner="alice@example.com")
        dest = os.path.join(self.tmpdir.name, "uploads", "alice@example.com", "m_nsu_1.mp4")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"assembled-on-s3")

        nsu_err = ClientError(
            {"Error": {"Code": "NoSuchUpload", "Message": "Upload already completed"}},
            "CompleteMultipartUpload",
        )
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "false"}), \
             patch.object(self.test_storage, "complete_multipart_upload", side_effect=nsu_err), \
             patch("app.main.process_post_upload_tasks") as mock_post:
            res = self.client.post(
                "/api/matches/m_nsu_1/upload/complete",
                json={
                    "upload_id": "old_uid",
                    "parts": [{"PartNumber": 1, "ETag": "e1"}],
                    "original_filename": "raw.mp4",
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()["idempotent"])
            updated = self.test_db.get_match("m_nsu_1")
            self.assertEqual(updated["video_filename"], "alice@example.com/m_nsu_1.mp4")
            mock_post.assert_called_once()

    def test_complete_multipart_recovers_on_no_such_upload_enqueues_durable_job(self):
        self._create_match("m_nsu_durable", owner="alice@example.com")
        dest = os.path.join(self.tmpdir.name, "uploads", "alice@example.com", "m_nsu_durable.mp4")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"assembled-on-s3")

        nsu_err = ClientError(
            {"Error": {"Code": "NoSuchUpload", "Message": "Upload already completed"}},
            "CompleteMultipartUpload",
        )
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}), \
             patch.object(self.test_storage, "complete_multipart_upload", side_effect=nsu_err), \
             patch("app.main._enqueue_post_upload_if_durable") as mock_enqueue, \
             patch("app.main.process_post_upload_tasks") as mock_post:
            res = self.client.post(
                "/api/matches/m_nsu_durable/upload/complete",
                json={
                    "upload_id": "old_uid",
                    "parts": [{"PartNumber": 1, "ETag": "e1"}],
                    "original_filename": "raw.mp4",
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()["idempotent"])
            updated = self.test_db.get_match("m_nsu_durable")
            self.assertEqual(updated["video_filename"], "alice@example.com/m_nsu_durable.mp4")
            self.assertEqual(updated["post_processing_status"], "queued")
            mock_enqueue.assert_called_once()
            mock_post.assert_not_called()

    def test_complete_multipart_fails_500_on_no_such_upload_when_object_missing(self):
        self._create_match("m_nsu_missing", owner="alice@example.com")
        nsu_err = ClientError(
            {"Error": {"Code": "NoSuchUpload", "Message": "No such upload"}},
            "CompleteMultipartUpload",
        )
        with patch.object(self.test_storage, "complete_multipart_upload", side_effect=nsu_err):
            res = self.client.post(
                "/api/matches/m_nsu_missing/upload/complete",
                json={
                    "upload_id": "bad_uid",
                    "parts": [{"PartNumber": 1, "ETag": "e1"}],
                    "original_filename": "raw.mp4",
                },
            )
            self.assertEqual(res.status_code, 500)


if __name__ == "__main__":
    unittest.main()
