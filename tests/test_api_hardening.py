import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

_DEFAULT_TEST_DIR = os.path.join(tempfile.gettempdir(), "tt_api_hardening_default")
os.environ.setdefault("DB_TYPE", "local")
os.environ.setdefault("STORAGE_TYPE", "local")
os.environ.setdefault("LOCAL_STORAGE_DIR", _DEFAULT_TEST_DIR)
os.environ.setdefault("SQLITE_DB_PATH", os.path.join(_DEFAULT_TEST_DIR, "metadata.db"))

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import app.main as main_mod
import app.render_adapter as render_adapter_mod
from app.database import SQLiteRepository
from app.models import Event, Match, MatchUpdate, RenderJob
from app.storage import LocalStorageProvider, S3StorageProvider


class TestModelsAndStorageHardening(unittest.TestCase):
    def test_models_include_post_processing_and_queued_render_status(self):
        job = RenderJob(status="queued")
        self.assertEqual(job.status, "queued")
        status_desc = RenderJob.model_fields["status"].description
        for token in ("queued", "pending", "rendering", "completed", "failed"):
            self.assertIn(token, status_desc)

        mu = MatchUpdate(post_processing_status="queued", post_processing_stage="Queued for optimization")
        self.assertEqual(mu.post_processing_status, "queued")
        self.assertEqual(mu.post_processing_stage, "Queued for optimization")

        m = Match(
            name="Test",
            player1="A",
            player2="B",
            post_processing_status="processing",
            post_processing_stage="Optimizing FastStart",
        )
        self.assertEqual(m.post_processing_status, "processing")
        self.assertEqual(m.post_processing_stage, "Optimizing FastStart")

    def test_local_storage_object_exists_and_expiration_signature(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            provider = LocalStorageProvider(base_dir=tmpdir)
            self.assertFalse(provider.object_exists("uploads/missing.mp4"))

            target = os.path.join(tmpdir, "uploads", "present.mp4")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(b"video")

            self.assertTrue(provider.object_exists("uploads/present.mp4"))
            url = provider.generate_presigned_upload_part_url(
                "uploads/present.mp4", "up1", 1, expiration=21600
            )
            self.assertIn("upload_id=up1", url)
            self.assertIn("part_number=1", url)

    @patch("boto3.client")
    def test_s3_storage_object_exists_and_6h_part_url_expiration(self, mock_boto):
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        provider = S3StorageProvider(bucket_name="test-bucket")

        # Exists -> True
        mock_client.head_object.return_value = {"ContentLength": 123}
        self.assertTrue(provider.object_exists("uploads/a.mp4"))

        # 404 / NoSuchKey / NotFound -> False
        for code, http_status in [("404", 404), ("NoSuchKey", 404), ("NotFound", 404)]:
            mock_client.head_object.side_effect = ClientError(
                {"Error": {"Code": code, "Message": "missing"}, "ResponseMetadata": {"HTTPStatusCode": http_status}},
                "HeadObject",
            )
            self.assertFalse(provider.object_exists("uploads/missing.mp4"))

        # Non-404 ClientError -> False safely without raising
        mock_client.head_object.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
            "HeadObject",
        )
        self.assertFalse(provider.object_exists("uploads/denied.mp4"))

        # Default expiration is 21600 (6 hours)
        mock_client.generate_presigned_url.return_value = "https://s3.example.com/part1"
        url = provider.generate_presigned_upload_part_url("uploads/a.mp4", "uid1", 2)
        self.assertEqual(url, "https://s3.example.com/part1")
        mock_client.generate_presigned_url.assert_called_once_with(
            ClientMethod="upload_part",
            Params={
                "Bucket": "test-bucket",
                "Key": "uploads/a.mp4",
                "UploadId": "uid1",
                "PartNumber": 2,
            },
            ExpiresIn=21600,
        )


class TestApiHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tt_api_hardening_")
        self.test_db = SQLiteRepository(os.path.join(self.tmpdir, "test.db"))
        self.test_storage = LocalStorageProvider(base_dir=self.tmpdir)
        self.mock_job_repo = MagicMock()
        self.mock_job_repo.get_queue_stats.return_value = {
            "queued_jobs": 2,
            "active_jobs": 1,
            "active": [{"job_id": "j1", "type": "render", "match_id": "m1"}],
        }
        self.mock_job_repo.list_jobs.return_value = []
        self.mock_job_repo.request_cancel.return_value = 0

        self.db_patcher = patch.object(main_mod, "db", self.test_db)
        self.storage_patcher = patch.object(main_mod, "storage", self.test_storage)
        self.job_repo_patcher = patch.object(main_mod, "job_repo", self.mock_job_repo)
        self.db_patcher.start()
        self.storage_patcher.start()
        self.job_repo_patcher.start()

        self.client = TestClient(main_mod.app)

    def tearDown(self):
        main_mod.app.dependency_overrides.clear()
        with render_adapter_mod._render_state_lock:
            render_adapter_mod.ACTIVE_RENDER_JOBS.clear()
            render_adapter_mod.RUNNING_PROCESSES.clear()
            render_adapter_mod.CANCELLED_RENDER_JOBS.clear()
        self.job_repo_patcher.stop()
        self.storage_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_match(self, match_id="m_hard_1", owner="owner@example.com", owner_id="owner-sub", **kwargs):
        data = {
            "id": match_id,
            "name": "Hardening Match",
            "player1": "Alice",
            "player2": "Bob",
            "owner_username": owner,
            "owner_id": owner_id,
            "video_filename": f"{owner_id}/{match_id}.mp4",
            "original_filename": "match.mp4",
            "events": [Event(start=1.0, end=3.0, winner="Alice", game=1, isHighlight=True).model_dump()],
        }
        data.update(kwargs)
        self.test_db.create_match(data)
        return data

    # --- /api/health & /api/admin/worker-status ---
    def test_health_endpoint_ok_and_degraded_durable_mode(self):
        with patch.dict(os.environ, {
            "USE_DURABLE_WORKER": "true",
            "APP_VERSION": "2.1.0",
            "GIT_COMMIT_SHA": "abc1234",
            "ALLOWED_BETA_EMAILS": "owner@example.com",
            "DISABLE_AUTH": "false",
        }):
            # Unauthenticated access succeeds
            resp = self.client.get("/api/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["status"], "ok")
            self.assertEqual(body["version"], "2.1.0")
            self.assertEqual(body["commit"], "abc1234")
            self.assertEqual(body["worker"], {"mode": "durable", "queued_jobs": 2, "active_jobs": 1})

            # Degraded job repo still returns HTTP 200 with status="ok" and worker.status="unavailable"
            self.mock_job_repo.get_queue_stats.side_effect = RuntimeError("dynamo timeout")
            resp_deg = self.client.get("/api/health")
            self.assertEqual(resp_deg.status_code, 200)
            self.assertEqual(resp_deg.json()["status"], "ok")
            self.assertEqual(resp_deg.json()["worker"], {"mode": "durable", "status": "unavailable"})

    def test_health_endpoint_in_process_mode(self):
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "false"}):
            resp = self.client.get("/api/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["status"], "ok")
            self.assertEqual(body["worker"]["mode"], "in_process")
            self.assertIn("queued_jobs", body["worker"])
            self.assertIn("active_jobs", body["worker"])

    def test_admin_worker_status_auth_and_payload(self):
        with patch.dict(os.environ, {
            "USE_DURABLE_WORKER": "true",
            "ALLOWED_BETA_EMAILS": "owner@example.com,admin@example.com",
            "DISABLE_AUTH": "false",
            "ADMIN_EMAILS": "",
        }):
            unauth = self.client.get("/api/admin/worker-status")
            self.assertEqual(unauth.status_code, 401)

            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            # Empty ADMIN_EMAILS fails closed with 403 when auth is enabled
            no_admin_cfg = self.client.get("/api/admin/worker-status")
            self.assertEqual(no_admin_cfg.status_code, 403)

            # Non-admin user -> 403
            with patch.dict(os.environ, {"ADMIN_EMAILS": "admin@example.com"}):
                non_admin = self.client.get("/api/admin/worker-status")
                self.assertEqual(non_admin.status_code, 403)

            # Admin user -> 200
            with patch.dict(os.environ, {"ADMIN_EMAILS": "admin@example.com, owner@example.com"}):
                resp = self.client.get("/api/admin/worker-status")
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["mode"], "durable")
                self.assertEqual(body["queued_jobs"], 2)
                self.assertEqual(body["active_jobs"], 1)
                self.assertEqual(body["active"][0]["job_id"], "j1")

    # --- Startup cleanup hooks ---
    def test_startup_cleanup_skipped_in_durable_mode_and_runs_in_legacy_mode(self):
        self._create_match(
            match_id="m_startup_1",
            renders=[
                RenderJob(id="r_active", status="rendering", progress=45, stage="Encoding").model_dump()
            ],
        )
        preview_tmp = os.path.join(self.tmpdir, "m_startup_1_720p.mp4")
        with open(preview_tmp, "wb") as f:
            f.write(b"temp")

        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            with patch.object(main_mod, "cleanup_stale_preview_temp_files") as mock_clean_previews:
                main_mod.run_legacy_startup_render_cleanup()
                main_mod.cleanup_stale_previews_on_startup()
                mock_clean_previews.assert_not_called()

        still_rendering = self.test_db.get_match("m_startup_1")["renders"][0]
        self.assertEqual(still_rendering["status"], "rendering")
        self.assertEqual(still_rendering["progress"], 45)

        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "false"}):
            with patch.object(main_mod, "cleanup_stale_preview_temp_files", return_value=1) as mock_clean_previews:
                main_mod.run_legacy_startup_render_cleanup()
                main_mod.cleanup_stale_previews_on_startup()
                mock_clean_previews.assert_called_once()

        cleaned_render = self.test_db.get_match("m_startup_1")["renders"][0]
        self.assertEqual(cleaned_render["status"], "failed")
        self.assertEqual(cleaned_render["stage"], "Cancelled")

    # --- Render enqueue & cross-process cancel ---
    @patch("app.main.execute_render_job")
    def test_create_render_durable_mode_enqueues_without_background_task(self, mock_exec):
        self._create_match(match_id="m_ren_1")
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp = self.client.post("/api/matches/m_ren_1/renders", json={"type": "full_match"})
        self.assertEqual(resp.status_code, 202)
        job = resp.json()
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["progress"], 0)
        self.assertEqual(job["stage"], "Queued for worker")
        mock_exec.assert_not_called()
        self.mock_job_repo.enqueue_job.assert_called_once_with(
            job_type="render",
            match_id="m_ren_1",
            priority=1,
            render_id=job["id"],
            dedup_key=f"render:{job['id']}",
            payload={"match_id": "m_ren_1", "render_id": job["id"]},
        )

    def test_cancel_render_durable_queued_vs_running(self):
        self._create_match(
            match_id="m_cancel_1",
            renders=[
                RenderJob(id="r_queued", status="queued", progress=0, stage="Queued for worker").model_dump(),
                RenderJob(id="r_running", status="rendering", progress=40, stage="Encoding").model_dump(),
            ],
        )

        # Case 1: queued (no running row in jobs table) -> immediately failed/Cancelled
        self.mock_job_repo.list_jobs.return_value = []
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp_q = self.client.post("/api/matches/m_cancel_1/renders/r_queued/cancel")
        self.assertEqual(resp_q.status_code, 200)
        self.mock_job_repo.request_cancel.assert_called_with(match_id="m_cancel_1", render_id="r_queued")
        renders_after_q = {r["id"]: r for r in self.test_db.get_match("m_cancel_1")["renders"]}
        self.assertEqual(renders_after_q["r_queued"]["status"], "failed")
        self.assertEqual(renders_after_q["r_queued"]["stage"], "Cancelled")
        self.assertEqual(renders_after_q["r_queued"]["progress"], 0)
        self.assertIsNotNone(renders_after_q["r_queued"]["completed_at"])

        # Case 2: running job row exists -> set stage="Cancelling..." and keep status="rendering"
        self.mock_job_repo.list_jobs.return_value = [
            {"job_id": "j_run", "render_id": "r_running", "status": "running"}
        ]
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp_r = self.client.post("/api/matches/m_cancel_1/renders/r_running/cancel")
        self.assertEqual(resp_r.status_code, 200)
        renders_after_r = {r["id"]: r for r in self.test_db.get_match("m_cancel_1")["renders"]}
        self.assertEqual(renders_after_r["r_running"]["status"], "rendering")
        self.assertEqual(renders_after_r["r_running"]["stage"], "Cancelling...")

    # --- Multipart upload initialize, refresh-urls, idempotent complete, abort ---
    def test_upload_initialize_and_refresh_urls_use_6h_expiration_and_auth(self):
        self._create_match(match_id="m_up_1", owner="owner@example.com", owner_id="owner-sub")
        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.initiate_multipart_upload.return_value = "upload-123"
        mock_storage.generate_presigned_upload_part_url.side_effect = (
            lambda remote_name, upload_id, part_number, expiration=21600: f"https://s3/{upload_id}/{part_number}?exp={expiration}"
        )

        with patch.object(main_mod, "storage", mock_storage), patch.dict(
            os.environ,
            {"ALLOWED_BETA_EMAILS": "owner@example.com,other@example.com", "DISABLE_AUTH": "false"},
        ):
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            file_size = 120 * 1024 * 1024  # 3 parts @ 50MB
            init_resp = self.client.post(
                "/api/matches/m_up_1/upload/initialize",
                json={"filename": "match.mp4", "file_size": file_size},
            )
            self.assertEqual(init_resp.status_code, 200)
            self.assertEqual(len(init_resp.json()["parts"]), 3)
            self.assertTrue(all("exp=21600" in p["UploadUrl"] for p in init_resp.json()["parts"]))

            # Refresh subset of parts
            ref_resp = self.client.post(
                "/api/matches/m_up_1/upload/refresh-urls",
                json={
                    "upload_id": "upload-123",
                    "original_filename": "match.mp4",
                    "file_size": file_size,
                    "part_numbers": [3, 1, 3],
                },
            )
            self.assertEqual(ref_resp.status_code, 200)
            parts = ref_resp.json()["parts"]
            self.assertEqual([p["PartNumber"] for p in parts], [1, 3])
            self.assertTrue(all("exp=21600" in p["UploadUrl"] for p in parts))

            # Refresh all parts when part_numbers omitted
            ref_all = self.client.post(
                "/api/matches/m_up_1/upload/refresh-urls",
                json={
                    "upload_id": "upload-123",
                    "original_filename": "match.mp4",
                    "file_size": file_size,
                },
            )
            self.assertEqual(ref_all.status_code, 200)
            self.assertEqual([p["PartNumber"] for p in ref_all.json()["parts"]], [1, 2, 3])

            # Invalid part_numbers -> 400
            ref_bad = self.client.post(
                "/api/matches/m_up_1/upload/refresh-urls",
                json={
                    "upload_id": "upload-123",
                    "original_filename": "match.mp4",
                    "file_size": file_size,
                    "part_numbers": [99],
                },
            )
            self.assertEqual(ref_bad.status_code, 400)

            # Wrong owner -> 403
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "other@example.com",
                "sub": "other-sub",
                "authenticated": True,
            }
            ref_forbidden = self.client.post(
                "/api/matches/m_up_1/upload/refresh-urls",
                json={
                    "upload_id": "upload-123",
                    "original_filename": "match.mp4",
                    "file_size": file_size,
                },
            )
            self.assertEqual(ref_forbidden.status_code, 403)

    def test_upload_complete_idempotent_already_recorded_and_nosuchupload_recovery(self):
        # 1. Normal completion in durable mode sets post_processing fields and enqueues job
        self._create_match(match_id="m_comp_1", video_filename=None, original_filename=None)
        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.base_dir = self.tmpdir
        mock_storage.complete_multipart_upload.return_value = True
        mock_storage.object_exists.return_value = True

        payload = {
            "upload_id": "up-1",
            "original_filename": "raw.mp4",
            "parts": [{"PartNumber": 1, "ETag": '"e1"'}],
        }
        with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp1 = self.client.post("/api/matches/m_comp_1/upload/complete", json=payload)
            self.assertEqual(resp1.status_code, 200)
            self.assertEqual(resp1.json()["status"], "upload_successful")
            self.assertNotIn("idempotent", resp1.json())
            updated = self.test_db.get_match("m_comp_1")
            self.assertEqual(updated["post_processing_status"], "queued")
            self.assertEqual(updated["post_processing_stage"], "Queued for optimization")
            self.mock_job_repo.enqueue_job.assert_called_once()
            enq_kwargs = self.mock_job_repo.enqueue_job.call_args.kwargs
            self.assertEqual(enq_kwargs["job_type"], "post_upload")
            self.assertEqual(enq_kwargs["priority"], 2)
            self.assertEqual(enq_kwargs["dedup_key"], "post_upload:m_comp_1")

            # 2. Retry when already recorded and object exists -> idempotent 200 without duplicate complete or enqueue
            mock_storage.complete_multipart_upload.reset_mock()
            self.mock_job_repo.enqueue_job.reset_mock()
            resp2 = self.client.post("/api/matches/m_comp_1/upload/complete", json=payload)
            self.assertEqual(resp2.status_code, 200)
            self.assertTrue(resp2.json()["idempotent"])
            mock_storage.complete_multipart_upload.assert_not_called()
            self.mock_job_repo.enqueue_job.assert_not_called()

        # 3. NoSuchUpload error when object exists in S3 -> idempotent recovery (heals DB and returns 200)
        self._create_match(match_id="m_comp_2", video_filename=None, original_filename=None)
        mock_storage.complete_multipart_upload.side_effect = ClientError(
            {"Error": {"Code": "NoSuchUpload", "Message": "The specified upload does not exist."}},
            "CompleteMultipartUpload",
        )
        mock_storage.object_exists.return_value = True
        self.mock_job_repo.enqueue_job.reset_mock()

        with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp3 = self.client.post("/api/matches/m_comp_2/upload/complete", json=payload)
        self.assertEqual(resp3.status_code, 200)
        self.assertTrue(resp3.json()["idempotent"])
        self.assertEqual(self.test_db.get_match("m_comp_2")["video_filename"], "owner-sub/m_comp_2.mp4")
        self.mock_job_repo.enqueue_job.assert_called_once()

        # 4. NoSuchUpload when object does NOT exist -> 500
        self._create_match(match_id="m_comp_3", video_filename=None, original_filename=None)
        mock_storage.object_exists.return_value = False
        with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp4 = self.client.post("/api/matches/m_comp_3/upload/complete", json=payload)
        self.assertEqual(resp4.status_code, 500)

    def test_upload_abort_requires_auth_match_existence_and_ownership(self):
        self._create_match(match_id="m_abort_1", owner="owner@example.com", owner_id="owner-sub")
        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.abort_multipart_upload.return_value = True

        with patch.object(main_mod, "storage", mock_storage), patch.dict(
            os.environ,
            {"ALLOWED_BETA_EMAILS": "owner@example.com,other@example.com", "DISABLE_AUTH": "false"},
        ):
            # Unauthenticated -> 401
            unauth = self.client.post(
                "/api/matches/m_abort_1/upload/abort?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(unauth.status_code, 401)
            mock_storage.abort_multipart_upload.assert_not_called()

            # Missing match -> 404
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            missing = self.client.post(
                "/api/matches/no_such_match/upload/abort?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(missing.status_code, 404)

            # Non-owner -> 403
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "other@example.com",
                "sub": "other-sub",
                "authenticated": True,
            }
            forbidden = self.client.post(
                "/api/matches/m_abort_1/upload/abort?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(forbidden.status_code, 403)
            mock_storage.abort_multipart_upload.assert_not_called()

            # Owner -> 200
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            ok = self.client.post(
                "/api/matches/m_abort_1/upload/abort?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(ok.status_code, 200)
            mock_storage.abort_multipart_upload.assert_called_once()

    # --- Preview durable enqueue & S3 thumbnail leak fix & delete cancel ---
    def test_stream_preview_enqueues_durable_job_and_survives_enqueue_error(self):
        rel = "owner-sub/m_prev_1.mp4"
        full = os.path.join(self.tmpdir, "uploads", rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"ORIGINAL_BYTES")
        self._create_match(match_id="m_prev_1", video_filename=rel, height=1080)

        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true", "STORAGE_TYPE": "local"}):
            resp = self.client.get("/api/matches/m_prev_1/preview?res=480p")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"ORIGINAL_BYTES")
        self.mock_job_repo.enqueue_job.assert_called_once_with(
            job_type="preview",
            match_id="m_prev_1",
            priority=3,
            dedup_key="preview:m_prev_1",
            payload={"match_id": "m_prev_1"},
        )

        # Transient enqueue error must NOT break video stream response
        self.mock_job_repo.enqueue_job.side_effect = RuntimeError("queue temporarily down")
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true", "STORAGE_TYPE": "local"}):
            resp2 = self.client.get("/api/matches/m_prev_1/preview?res=480p")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.content, b"ORIGINAL_BYTES")

    @patch("app.video_utils.generate_frame_thumbnail")
    def test_thumbnail_s3_mode_uses_presigned_url_without_full_download(self, mock_gen_thumb):
        match_id = "m_thumb_s3"
        self._create_match(match_id=match_id, video_filename=f"owner-sub/{match_id}.mp4")

        mock_s3 = MagicMock(spec=S3StorageProvider)
        presigned = "https://s3.example.com/uploads/owner-sub/m_thumb_s3.mp4?sig=xyz"
        mock_s3.get_download_url.return_value = presigned

        expected_dir = os.path.join(tempfile.gettempdir(), "tt_thumbs")
        expected_thumb = os.path.join(expected_dir, f"{match_id}_250.jpg")
        if os.path.exists(expected_thumb):
            os.remove(expected_thumb)

        def fake_thumb(src, dst, timestamp=0.0):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0fakejpeg")
            return True

        mock_gen_thumb.side_effect = fake_thumb

        try:
            with patch.object(main_mod, "storage", mock_s3), patch.dict(os.environ, {"STORAGE_TYPE": "s3"}):
                resp = self.client.get(f"/api/matches/{match_id}/thumbnail?time=2.5")

            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["content-type"], "image/jpeg")
            mock_s3.download_file.assert_not_called()
            mock_s3.get_download_url.assert_called_once_with(
                f"uploads/owner-sub/{match_id}.mp4", expiration=600
            )
            mock_gen_thumb.assert_called_once_with(presigned, expected_thumb, timestamp=2.5)
        finally:
            if os.path.exists(expected_thumb):
                os.remove(expected_thumb)

    def test_delete_match_cancels_jobs_before_deleting_and_tolerates_cancel_error(self):
        self._create_match(match_id="m_del_1")
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp = self.client.delete("/api/matches/m_del_1")
        self.assertEqual(resp.status_code, 200)
        self.mock_job_repo.request_cancel.assert_called_once_with(match_id="m_del_1")
        self.assertIsNone(self.test_db.get_match("m_del_1"))

        # Even if job queue cancel fails, deletion still succeeds
        self._create_match(match_id="m_del_2")
        self.mock_job_repo.request_cancel.side_effect = RuntimeError("queue offline")
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp2 = self.client.delete("/api/matches/m_del_2")
        self.assertEqual(resp2.status_code, 200)
        self.assertIsNone(self.test_db.get_match("m_del_2"))

    def test_delete_render_job_cancels_durable_job_and_tolerates_cancel_error(self):
        self._create_match(
            match_id="m_del_ren_1",
            renders=[
                RenderJob(id="r_del_1", status="queued", progress=0, stage="Queued for worker").model_dump(),
                RenderJob(id="r_del_2", status="rendering", progress=20, stage="Encoding").model_dump(),
            ],
        )
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp = self.client.delete("/api/matches/m_del_ren_1/renders/r_del_1")
        self.assertEqual(resp.status_code, 200)
        self.mock_job_repo.request_cancel.assert_called_once_with(
            match_id="m_del_ren_1", render_id="r_del_1"
        )
        remaining_ids = [r["id"] for r in self.test_db.get_match("m_del_ren_1")["renders"]]
        self.assertEqual(remaining_ids, ["r_del_2"])

        # Transient cancel failure must not block render deletion
        self.mock_job_repo.request_cancel.side_effect = RuntimeError("queue offline")
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp2 = self.client.delete("/api/matches/m_del_ren_1/renders/r_del_2")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(self.test_db.get_match("m_del_ren_1")["renders"], [])

    def test_upload_list_parts_requires_match_and_ownership_and_validates_ext(self):
        self._create_match(match_id="m_parts_1", owner="owner@example.com", owner_id="owner-sub")
        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.list_parts.return_value = [{"PartNumber": 1, "ETag": '"e1"'}]

        with patch.object(main_mod, "storage", mock_storage), patch.dict(
            os.environ,
            {"ALLOWED_BETA_EMAILS": "owner@example.com,other@example.com", "DISABLE_AUTH": "false"},
        ):
            # Missing match -> 404
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            missing = self.client.get(
                "/api/matches/no_such_match/upload/parts?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(missing.status_code, 404)
            mock_storage.list_parts.assert_not_called()

            # Non-owner -> 403
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "other@example.com",
                "sub": "other-sub",
                "authenticated": True,
            }
            forbidden = self.client.get(
                "/api/matches/m_parts_1/upload/parts?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(forbidden.status_code, 403)
            mock_storage.list_parts.assert_not_called()

            # Owner with invalid extension -> 400
            main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
                "email": "owner@example.com",
                "sub": "owner-sub",
                "authenticated": True,
            }
            bad_ext = self.client.get(
                "/api/matches/m_parts_1/upload/parts?upload_id=u1&original_filename=evil.exe"
            )
            self.assertEqual(bad_ext.status_code, 400)
            mock_storage.list_parts.assert_not_called()

            # Owner with valid match -> 200
            ok = self.client.get(
                "/api/matches/m_parts_1/upload/parts?upload_id=u1&original_filename=raw.mp4"
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["parts"], [{"PartNumber": 1, "ETag": '"e1"'}])
            mock_storage.list_parts.assert_called_once()

    def test_upload_complete_idempotent_reenqueues_when_post_processing_missing_or_failed(self):
        mock_storage = MagicMock(spec=S3StorageProvider)
        mock_storage.base_dir = self.tmpdir
        mock_storage.object_exists.return_value = True
        payload = {
            "upload_id": "up-1",
            "original_filename": "raw.mp4",
            "parts": [{"PartNumber": 1, "ETag": '"e1"'}],
        }

        for status_val in (None, "failed"):
            match_id = f"m_reenq_{status_val or 'none'}"
            self._create_match(
                match_id=match_id,
                video_filename=f"owner-sub/{match_id}.mp4",
                post_processing_status=status_val,
                post_processing_stage="Previous issue" if status_val else None,
            )
            self.mock_job_repo.enqueue_job.reset_mock()
            with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
                resp = self.client.post(f"/api/matches/{match_id}/upload/complete", json=payload)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["idempotent"])
            self.mock_job_repo.enqueue_job.assert_called_once()
            self.assertEqual(self.test_db.get_match(match_id)["post_processing_status"], "queued")

        # Already queued/processing/completed must NOT re-enqueue
        for status_val in ("queued", "processing", "completed"):
            match_id = f"m_skip_reenq_{status_val}"
            self._create_match(
                match_id=match_id,
                video_filename=f"owner-sub/{match_id}.mp4",
                post_processing_status=status_val,
            )
            self.mock_job_repo.enqueue_job.reset_mock()
            with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
                resp = self.client.post(f"/api/matches/{match_id}/upload/complete", json=payload)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["idempotent"])
            self.mock_job_repo.enqueue_job.assert_not_called()

        # NoSuchUpload recovery when video_filename exists but post_processing_status is failed -> re-enqueue
        self._create_match(
            match_id="m_nsu_failed",
            video_filename="owner-sub/m_nsu_failed.mp4",
            post_processing_status="failed",
        )
        mock_storage.complete_multipart_upload.side_effect = ClientError(
            {"Error": {"Code": "NoSuchUpload", "Message": "gone"}},
            "CompleteMultipartUpload",
        )
        # Force NoSuchUpload branch by temporarily making first object_exists False, second True
        mock_storage.object_exists.side_effect = [False, True]
        self.mock_job_repo.enqueue_job.reset_mock()
        with patch.object(main_mod, "storage", mock_storage), patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            resp_nsu = self.client.post("/api/matches/m_nsu_failed/upload/complete", json=payload)
        self.assertEqual(resp_nsu.status_code, 200)
        self.assertTrue(resp_nsu.json()["idempotent"])
        self.mock_job_repo.enqueue_job.assert_called_once()
        self.assertEqual(self.test_db.get_match("m_nsu_failed")["post_processing_status"], "queued")

    def test_upload_complete_and_abort_reject_invalid_extension(self):
        self._create_match(match_id="m_ext_1")
        comp = self.client.post(
            "/api/matches/m_ext_1/upload/complete",
            json={
                "upload_id": "up-1",
                "original_filename": "malware.sh",
                "parts": [{"PartNumber": 1, "ETag": '"e1"'}],
            },
        )
        self.assertEqual(comp.status_code, 400)

        abort = self.client.post(
            "/api/matches/m_ext_1/upload/abort?upload_id=up-1&original_filename=malware.sh"
        )
        self.assertEqual(abort.status_code, 400)

    def test_stream_preview_480p_skips_enqueue_for_sd_480_source(self):
        rel = "owner-sub/m_sd480.mp4"
        full = os.path.join(self.tmpdir, "uploads", rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"SD_480_VIDEO")
        self._create_match(
            match_id="m_sd480",
            video_filename=rel,
            preview_video_filename=None,
            preview_video_480p_filename=None,
            height=480,
        )
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true", "STORAGE_TYPE": "local"}):
            resp = self.client.get("/api/matches/m_sd480/preview?res=480p")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"SD_480_VIDEO")
        self.mock_job_repo.enqueue_job.assert_not_called()

    def test_serve_spa_frontend_escapes_google_client_id_with_json_dumps(self):
        malicious_id = "abc';alert(1);//"
        with patch.dict(os.environ, {"GOOGLE_CLIENT_ID": malicious_id}):
            resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        if "window.GOOGLE_CLIENT_ID" in resp.text:
            self.assertIn(f'window.GOOGLE_CLIENT_ID = "{malicious_id}";', resp.text)
            self.assertNotIn(f"window.GOOGLE_CLIENT_ID = '{malicious_id}';", resp.text)


if __name__ == "__main__":
    unittest.main()
