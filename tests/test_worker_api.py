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
from app.jobs import SQLiteJobRepository
from app.models import Event, Match, RenderJob
from app.storage import LocalStorageProvider


class TestWorkerApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmpdir.name, "metadata.db")
        self.test_db = SQLiteRepository(db_path=db_path)
        self.test_jobs = SQLiteJobRepository(db_path=db_path)
        self.test_storage = LocalStorageProvider(base_dir=self.tmpdir.name)
        self.orig_db = main_mod.db
        self.orig_storage = main_mod.storage
        self.orig_job_repo = main_mod.job_repo
        main_mod.db = self.test_db
        main_mod.storage = self.test_storage
        main_mod.job_repo = self.test_jobs
        self.client = TestClient(main_mod.app)

    def tearDown(self):
        main_mod.app.dependency_overrides.clear()
        main_mod.db = self.orig_db
        main_mod.storage = self.orig_storage
        main_mod.job_repo = self.orig_job_repo
        self.tmpdir.cleanup()

    def _create_match(self, match_id="m_w1", owner="alice@example.com", **extra):
        data = Match(
            id=match_id,
            name="Worker Match",
            player1="Alice",
            player2="Bob",
            owner_username=owner,
            owner_id=owner,
            **extra,
        ).model_dump()
        self.test_db.create_match(data)
        return data

    def test_health_reports_durable_worker_stats_and_unavailable_degradation(self):
        self.test_jobs.enqueue_job("render", "m1", priority=1, render_id="r1", dedup_key="render:r1")
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["worker"]["mode"], "durable")
        self.assertEqual(body["worker"]["queued_jobs"], 1)
        self.assertEqual(body["worker"]["active_jobs"], 0)

        # Degraded queue still returns HTTP 200 with worker.status == "unavailable"
        broken_repo = MagicMock()
        broken_repo.get_queue_stats.side_effect = RuntimeError("ddb down")
        main_mod.job_repo = broken_repo
        res_deg = self.client.get("/api/health")
        self.assertEqual(res_deg.status_code, 200)
        self.assertEqual(res_deg.json()["worker"]["status"], "unavailable")

        # In-process mode
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "false"}):
            res_legacy = self.client.get("/api/health")
            self.assertEqual(res_legacy.status_code, 200)
            self.assertEqual(res_legacy.json()["worker"]["mode"], "in_process")

    def test_admin_worker_status_enforces_admin_emails_fail_closed(self):
        with patch.dict(os.environ, {"DISABLE_AUTH": "false", "ALLOWED_BETA_EMAILS": "alice@example.com,admin@example.com"}):
            # 401 unauthenticated
            self.assertEqual(self.client.get("/api/admin/worker-status").status_code, 401)

        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "alice@example.com",
            "authenticated": True,
        }
        # Fail closed when ADMIN_EMAILS empty
        with patch.dict(os.environ, {"ADMIN_EMAILS": ""}):
            self.assertEqual(self.client.get("/api/admin/worker-status").status_code, 403)

        # 403 for non-admin beta user
        with patch.dict(os.environ, {"ADMIN_EMAILS": "admin@example.com"}):
            self.assertEqual(self.client.get("/api/admin/worker-status").status_code, 403)

        # 200 for authorized admin
        main_mod.app.dependency_overrides[main_mod.get_current_user] = lambda: {
            "email": "admin@example.com",
            "authenticated": True,
        }
        with patch.dict(os.environ, {"ADMIN_EMAILS": "admin@example.com"}):
            res = self.client.get("/api/admin/worker-status")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["mode"], "durable")
            self.assertIn("queued_jobs", res.json())

    def test_startup_cleanups_skip_when_durable_mode_enabled(self):
        self._create_match(
            "m_startup",
            video_filename="alice/m_startup.mp4",
            renders=[RenderJob(id="r_active", status="rendering", progress=50, stage="Encoding")],
        )
        with patch.dict(os.environ, {"USE_DURABLE_WORKER": "true"}):
            main_mod.run_legacy_startup_render_cleanup()
        rec = self.test_db.get_match("m_startup")
        self.assertEqual(rec["renders"][0]["status"], "rendering")

    def test_durable_render_enqueue_cancel_and_delete(self):
        self._create_match(
            "m_ren",
            video_filename="alice@example.com/m_ren.mp4",
            events=[Event(start=1.0, end=4.0, winner="Alice", isHighlight=True, game=1)],
        )
        with patch("app.main.execute_render_job") as mock_exec:
            res = self.client.post("/api/matches/m_ren/renders", json={"type": "full_match"})
            self.assertEqual(res.status_code, 202)
            render_id = res.json()["id"]
            self.assertEqual(res.json()["status"], "queued")
            mock_exec.assert_not_called()

        jobs = self.test_jobs.list_jobs(match_id="m_ren", job_type="render")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["render_id"], render_id)

        # Cancel while queued -> immediately marks render failed/Cancelled
        res_cancel = self.client.post(f"/api/matches/m_ren/renders/{render_id}/cancel")
        self.assertEqual(res_cancel.status_code, 200)
        self.assertEqual(self.test_jobs.get_job(jobs[0]["job_id"])["status"], "cancelled")
        rec = self.test_db.get_match("m_ren")
        self.assertEqual(rec["renders"][0]["status"], "failed")
        self.assertEqual(rec["renders"][0]["stage"], "Cancelled")

        # Create second render, claim as running, then cancel -> stage becomes "Cancelling..."
        res2 = self.client.post("/api/matches/m_ren/renders", json={"type": "highlights"})
        render_id_2 = res2.json()["id"]
        claimed = self.test_jobs.claim_next_job("worker-1")
        self.assertEqual(claimed["render_id"], render_id_2)

        res_cancel_2 = self.client.post(f"/api/matches/m_ren/renders/{render_id_2}/cancel")
        self.assertEqual(res_cancel_2.status_code, 200)
        self.assertTrue(self.test_jobs.is_cancel_requested(claimed["job_id"]))
        rec2 = self.test_db.get_match("m_ren")
        r2 = next(r for r in rec2["renders"] if r["id"] == render_id_2)
        self.assertEqual(r2["stage"], "Cancelling...")

        # Delete render also requests cancel on durable job
        res3 = self.client.post("/api/matches/m_ren/renders", json={"type": "full_match"})
        render_id_3 = res3.json()["id"]
        del_res = self.client.delete(f"/api/matches/m_ren/renders/{render_id_3}")
        self.assertEqual(del_res.status_code, 200)
        j3 = [j for j in self.test_jobs.list_jobs(match_id="m_ren") if j.get("render_id") == render_id_3][0]
        self.assertEqual(j3["status"], "cancelled")

    def test_complete_multipart_and_preview_enqueue_durable_jobs_and_delete_match_cancels(self):
        self._create_match("m_up_dur", owner="alice@example.com")
        with patch.object(self.test_storage, "complete_multipart_upload", return_value=True):
            res = self.client.post(
                "/api/matches/m_up_dur/upload/complete",
                json={
                    "upload_id": "u1",
                    "parts": [{"PartNumber": 1, "ETag": "e1"}],
                    "original_filename": "match.mp4",
                },
            )
            self.assertEqual(res.status_code, 200)

        rec = self.test_db.get_match("m_up_dur")
        self.assertEqual(rec["post_processing_status"], "queued")
        post_jobs = self.test_jobs.list_jobs(match_id="m_up_dur", job_type="post_upload")
        self.assertEqual(len(post_jobs), 1)

        # Preview stream enqueues durable preview job
        video_path = os.path.join(self.tmpdir.name, "uploads", "alice@example.com", "m_up_dur.mp4")
        os.makedirs(os.path.dirname(video_path), exist_ok=True)
        with open(video_path, "wb") as f:
            f.write(b"fakevideo")
        res_prev = self.client.get("/api/matches/m_up_dur/preview?res=720p")
        self.assertEqual(res_prev.status_code, 200)
        prev_jobs = self.test_jobs.list_jobs(match_id="m_up_dur", job_type="preview")
        self.assertEqual(len(prev_jobs), 1)

        # Delete match cancels all active durable jobs
        del_match = self.client.delete("/api/matches/m_up_dur")
        self.assertEqual(del_match.status_code, 200)
        for j in self.test_jobs.list_jobs(match_id="m_up_dur"):
            self.assertEqual(j["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
