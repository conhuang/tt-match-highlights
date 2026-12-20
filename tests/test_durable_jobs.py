import http.server
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app.database import DynamoDBRepository, SQLiteRepository
from app.jobs import (
    DynamoDBJobRepository,
    SQLiteJobRepository,
    _get_path_lock,
    get_job_repository,
)
from app.models import Event, Match, RenderJob, RenderOptions
from app.render_adapter import (
    build_ffmpeg_card_cmd,
    build_ffmpeg_clip_cmd,
    build_ffmpeg_concat_cmd,
    execute_render_job,
    run_cancellable_cmd,
)
from app.video_utils import (
    generate_frame_thumbnail,
    is_mp4_faststart,
    optimize_video_for_faststart,
)
from app.worker import WorkerRunner, cleanup_abandoned_work_dirs


def _make_box(box_type: bytes, payload: bytes, extended: bool = False) -> bytes:
    if extended:
        total = 16 + len(payload)
        return struct.pack(">I4sQ", 1, box_type, total) + payload
    total = 8 + len(payload)
    return struct.pack(">I4s", total, box_type) + payload


class _DDBError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.response = {"Error": {"Code": code, "Message": message or code}}


class _ConditionalError(_DDBError):
    def __init__(self):
        super().__init__("ConditionalCheckFailedException")


class _TxCanceledError(_DDBError):
    def __init__(self):
        super().__init__("TransactionCanceledException")


class TestSQLiteJobRepository(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tt_jobs_test_")
        self.db_path = os.path.join(self.tmpdir, "jobs.db")
        self.repo = SQLiteJobRepository(db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_memory_sqlite_repo_and_priority_fifo(self):
        mem_repo = SQLiteJobRepository(":memory:")
        j_prev = mem_repo.enqueue_job("preview", "m1", dedup_key="preview:m1")
        j_post = mem_repo.enqueue_job("post_upload", "m1", dedup_key="post_upload:m1")
        j_r1 = mem_repo.enqueue_job("render", "m1", render_id="r1", dedup_key="render:r1")
        j_r2 = mem_repo.enqueue_job("render", "m2", render_id="r2", dedup_key="render:r2")

        self.assertEqual(j_prev["priority"], 3)
        self.assertEqual(j_post["priority"], 2)
        self.assertEqual(j_r1["priority"], 1)

        order = [mem_repo.claim_next_job("w1")["job_id"] for _ in range(4)]
        self.assertEqual(order, [j_r1["job_id"], j_r2["job_id"], j_post["job_id"], j_prev["job_id"]])
        self.assertIsNone(mem_repo.claim_next_job("w1"))

    def test_path_lock_is_shared_per_resolved_path(self):
        alt_path = os.path.join(self.tmpdir, ".", "jobs.db")
        self.assertIs(_get_path_lock(self.db_path), _get_path_lock(alt_path))

    def test_dedup_against_queued_and_running_only(self):
        j1 = self.repo.enqueue_job("preview", "m1", dedup_key="preview:m1", payload={"a": 1})
        j2 = self.repo.enqueue_job("preview", "m1", dedup_key="preview:m1", payload={"a": 2})
        self.assertEqual(j1["job_id"], j2["job_id"])

        claimed = self.repo.claim_next_job("w1")
        self.assertEqual(claimed["job_id"], j1["job_id"])
        self.assertEqual(claimed["attempts"], 0)

        j3 = self.repo.enqueue_job("preview", "m1", dedup_key="preview:m1")
        self.assertEqual(j1["job_id"], j3["job_id"])

        self.assertTrue(self.repo.complete_job(j1["job_id"], worker_id="w1"))
        j4 = self.repo.enqueue_job("preview", "m1", dedup_key="preview:m1")
        self.assertNotEqual(j1["job_id"], j4["job_id"])

    def test_concurrent_claim_is_atomic(self):
        job = self.repo.enqueue_job("render", "m1", render_id="r1")
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def _worker(idx):
            barrier.wait()
            claimed = self.repo.claim_next_job(f"w-{idx}")
            if claimed:
                with lock:
                    results.append((idx, claimed["job_id"]))

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1], job["job_id"])

    def test_graceful_release_does_not_burn_attempts_and_heartbeat_guards_owner(self):
        job = self.repo.enqueue_job("render", "m1", render_id="r1")
        claimed = self.repo.claim_next_job("w1", lease_seconds=30)
        self.assertEqual(claimed["attempts"], 0)

        self.assertFalse(self.repo.heartbeat_job(job["job_id"], "wrong-worker", lease_seconds=60))
        self.assertTrue(self.repo.heartbeat_job(job["job_id"], "w1", lease_seconds=60))

        self.assertTrue(self.repo.release_job(job["job_id"], "w1", increment_attempts=False))
        after = self.repo.get_job(job["job_id"])
        self.assertEqual(after["status"], "queued")
        self.assertEqual(after["attempts"], 0)
        self.assertIsNone(after["worker_id"])
        self.assertIsNone(after["lease_until"])

        self.repo.claim_next_job("w2")
        self.assertTrue(self.repo.release_job(job["job_id"], "w2", error="boom", increment_attempts=True))
        after2 = self.repo.get_job(job["job_id"])
        self.assertEqual(after2["attempts"], 1)
        self.assertEqual(after2["error"], "boom")

    def test_request_cancel_queued_and_running_and_higher_priority(self):
        j_q = self.repo.enqueue_job("preview", "m1", dedup_key="preview:m1")
        j_r = self.repo.enqueue_job("render", "m2", render_id="r2", dedup_key="render:r2")

        self.assertTrue(self.repo.has_queued_higher_priority(3))
        self.assertFalse(self.repo.has_queued_higher_priority(1))

        self.assertEqual(self.repo.request_cancel(), 0)

        self.repo.claim_next_job("w1")
        affected_q = self.repo.request_cancel(job_id=j_q["job_id"])
        self.assertEqual(affected_q, 1)
        self.assertEqual(self.repo.get_job(j_q["job_id"])["status"], "cancelled")
        self.assertTrue(self.repo.is_cancel_requested(j_q["job_id"]))

        affected_r = self.repo.request_cancel(match_id="m2", render_id="r2")
        self.assertEqual(affected_r, 1)
        r_state = self.repo.get_job(j_r["job_id"])
        self.assertEqual(r_state["status"], "running")
        self.assertTrue(r_state["cancel_requested"])
        self.assertTrue(self.repo.is_cancel_requested(j_r["job_id"]))

        self.repo.release_job(j_r["job_id"], "w1", increment_attempts=False)
        self.assertEqual(self.repo.get_job(j_r["job_id"])["status"], "cancelled")

    def test_reclaim_stale_jobs_and_queue_stats_redacted(self):
        j1 = self.repo.enqueue_job("render", "m1", render_id="r1", max_attempts=2, payload={"secret_url": "https://s3?sig=xyz"})
        self.repo.claim_next_job("dead-worker", lease_seconds=90)

        stats = self.repo.get_queue_stats()
        self.assertEqual(stats["active_jobs"], 1)
        self.assertEqual(stats["queued_jobs"], 0)
        self.assertNotIn("payload", stats["active"][0])
        self.assertNotIn("error", stats["active"][0])
        self.assertFalse(stats["active"][0]["has_error"])
        self.assertNotIn("sig=xyz", json.dumps(stats))

        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.repo._open_connection() as conn:
            conn.execute(
                "UPDATE jobs SET lease_until = ?, heartbeat_at = ? WHERE job_id = ?",
                (old_ts, old_ts, j1["job_id"]),
            )

        reclaimed1 = self.repo.reclaim_stale_jobs(stale_after_seconds=90)
        self.assertEqual(len(reclaimed1), 1)
        self.assertEqual(reclaimed1[0]["reclaimed_action"], "requeued")
        self.assertEqual(reclaimed1[0]["attempts"], 1)
        self.assertEqual(reclaimed1[0]["status"], "queued")

        self.repo.claim_next_job("dead-worker-2", lease_seconds=90)
        stats_after = self.repo.get_queue_stats()
        self.assertTrue(stats_after["active"][0]["has_error"])
        self.assertNotIn("error", stats_after["active"][0])

        with self.repo._open_connection() as conn:
            conn.execute(
                "UPDATE jobs SET lease_until = ?, heartbeat_at = ? WHERE job_id = ?",
                (old_ts, old_ts, j1["job_id"]),
            )

        reclaimed2 = self.repo.reclaim_stale_jobs(stale_after_seconds=90)
        self.assertEqual(len(reclaimed2), 1)
        self.assertEqual(reclaimed2[0]["reclaimed_action"], "failed")
        self.assertEqual(reclaimed2[0]["status"], "failed")
        self.assertEqual(reclaimed2[0]["attempts"], 2)


class TestDynamoDBJobRepositoryAndFactory(unittest.TestCase):
    def _make_ddb_repo(self):
        fake_boto = MagicMock()
        table = MagicMock()
        client = MagicMock()
        fake_boto.resource.return_value.Table.return_value = table
        fake_boto.resource.return_value.meta.client = client
        return fake_boto, table, client

    def test_factory_env_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "jobs.db")
            with patch.dict(os.environ, {"DB_TYPE": "sqlite", "SQLITE_DB_PATH": db_path}, clear=False):
                self.assertIsInstance(get_job_repository(), SQLiteJobRepository)

            with patch.dict(os.environ, {"DB_TYPE": "", "STORAGE_TYPE": "local", "SQLITE_DB_PATH": db_path}, clear=False):
                self.assertIsInstance(get_job_repository(), SQLiteJobRepository)

            fake_boto, _, _ = self._make_ddb_repo()
            with patch.dict(
                os.environ,
                {"DB_TYPE": "dynamodb", "STORAGE_TYPE": "s3", "DYNAMODB_JOBS_TABLE_NAME": "custom_jobs", "AWS_REGION": "us-west-2"},
                clear=False,
            ), patch.dict(sys.modules, {"boto3": fake_boto}):
                repo = get_job_repository()
                self.assertIsInstance(repo, DynamoDBJobRepository)
                fake_boto.resource.assert_called_with("dynamodb", region_name="us-west-2")
                fake_boto.resource.return_value.Table.assert_called_with("custom_jobs")

    def test_dynamodb_gsi_query_fallback_and_ignores_dedup_items(self):
        fake_boto, table, _ = self._make_ddb_repo()
        dedup_row = {"job_id": "dedup#preview:m1", "active_job_id": "j2"}
        j1 = {"job_id": "j1", "type": "render", "priority": 1, "status": "queued", "cancel_requested": False, "created_at": "2026-01-01T00:00:01Z"}
        j2 = {"job_id": "j2", "type": "post_upload", "priority": 2, "status": "queued", "cancel_requested": False, "created_at": "2026-01-01T00:00:02Z"}
        table.query.side_effect = _DDBError("ValidationException", "The table does not have the specified index: status-priority-index")
        table.scan.return_value = {"Items": [dedup_row, j2, j1]}
        claimed_j2 = dict(j2, status="running", worker_id="w1")
        table.update_item.side_effect = [_ConditionalError(), {"Attributes": claimed_j2}]

        with patch.dict(sys.modules, {"boto3": fake_boto}):
            repo = DynamoDBJobRepository(table_name="tt_jobs", region_name="us-east-2")
            res = repo.claim_next_job("w1", lease_seconds=90)
            self.assertEqual(res["job_id"], "j2")
            self.assertEqual(table.update_item.call_count, 2)
            self.assertEqual(table.query.call_count, 1)
            self.assertFalse(repo._gsi_available)
            # Subsequent stats call does a single scan (no extra query) and ignores dedup# items
            table.scan.return_value = {"Items": [dedup_row, j2, {"job_id": "j3", "status": "running", "error": "secret/path"}]}
            stats = repo.get_queue_stats()
            self.assertEqual(stats["queued_jobs"], 1)
            self.assertEqual(stats["active_jobs"], 1)
            self.assertTrue(stats["active"][0]["has_error"])
            self.assertNotIn("error", stats["active"][0])
            self.assertEqual(table.query.call_count, 1)

    def test_dynamodb_transactional_dedup_enqueue_and_retry_on_conflict(self):
        fake_boto, table, client = self._make_ddb_repo()
        existing_job = {"job_id": "j_active", "type": "preview", "priority": 3, "match_id": "m1", "status": "queued", "cancel_requested": False}
        # First lock lookup: absent -> tx conflicts with concurrent enqueue; second lookup: lock exists pointing to active job
        table.get_item.side_effect = [
            {},
            {"Item": {"job_id": "dedup#preview:m1", "active_job_id": "j_active"}},
            {"Item": existing_job},
        ]
        client.transact_write_items.side_effect = [_TxCanceledError()]

        with patch.dict(sys.modules, {"boto3": fake_boto}):
            repo = DynamoDBJobRepository(table_name="tt_jobs", region_name="us-east-2")
            returned = repo.enqueue_job("preview", "m1", dedup_key="preview:m1")
            self.assertEqual(returned["job_id"], "j_active")
            self.assertEqual(client.transact_write_items.call_count, 1)
            tx_items = client.transact_write_items.call_args.kwargs["TransactItems"]
            self.assertEqual(len(tx_items), 2)
            self.assertEqual(tx_items[1]["Put"]["Item"]["job_id"], {"S": "dedup#preview:m1"})

    def test_dynamodb_release_job_retries_on_concurrent_cancel(self):
        fake_boto, table, _ = self._make_ddb_repo()
        table.get_item.side_effect = [
            {"Item": {"job_id": "j1", "status": "running", "worker_id": "w1", "attempts": 0, "cancel_requested": False}},
            {"Item": {"job_id": "j1", "status": "running", "worker_id": "w1", "attempts": 0, "cancel_requested": True}},
        ]
        table.update_item.side_effect = [_ConditionalError(), {}]

        with patch.dict(sys.modules, {"boto3": fake_boto}):
            repo = DynamoDBJobRepository(table_name="tt_jobs", region_name="us-east-2")
            self.assertTrue(repo.release_job("j1", "w1", increment_attempts=False))
            self.assertEqual(table.update_item.call_count, 2)
            first_cond = table.update_item.call_args_list[0].kwargs["ConditionExpression"]
            second_kwargs = table.update_item.call_args_list[1].kwargs
            self.assertIn("attribute_not_exists(cancel_requested)", first_cond)
            self.assertIn("cancel_requested = :true", second_kwargs["ConditionExpression"])
            self.assertEqual(second_kwargs["ExpressionAttributeValues"][":target_status"], "cancelled")
            self.assertIn(":ttl", second_kwargs["ExpressionAttributeValues"])

    def test_dynamodb_reclaim_stale_guards_observed_lease_and_sets_ttl(self):
        fake_boto, table, _ = self._make_ddb_repo()
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        stale_job = {
            "job_id": "j_stale", "type": "render", "priority": 1, "status": "running",
            "worker_id": "w1", "attempts": 0, "max_attempts": 3,
            "lease_until": old_ts, "heartbeat_at": old_ts, "updated_at": old_ts,
        }
        table.query.return_value = {"Items": [stale_job]}
        table.update_item.side_effect = [_ConditionalError()]

        with patch.dict(sys.modules, {"boto3": fake_boto}):
            repo = DynamoDBJobRepository(table_name="tt_jobs", region_name="us-east-2")
            reclaimed = repo.reclaim_stale_jobs(stale_after_seconds=90)
            self.assertEqual(reclaimed, [])
            cond = table.update_item.call_args.kwargs["ConditionExpression"]
            self.assertIn("lease_until = :obs_lease", cond)

            table.update_item.side_effect = None
            table.update_item.return_value = {}
            self.assertTrue(repo.complete_job("j_done", worker_id="w1"))
            self.assertIn("expires_at = :ttl", table.update_item.call_args.kwargs["UpdateExpression"])
            self.assertTrue(repo.fail_job("j_fail", "err", worker_id="w1"))
            self.assertIn("expires_at = :ttl", table.update_item.call_args.kwargs["UpdateExpression"])


class TestDatabaseMigrations(unittest.TestCase):
    def test_sqlite_wal_and_post_processing_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "meta.db")
            repo = SQLiteRepository(db_path=db_path)
            with repo._get_connection() as conn:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")

            repo.create_match({
                "id": "m1",
                "name": "Match 1",
                "player1": "A",
                "player2": "B",
                "post_processing_status": "queued",
                "post_processing_stage": "Waiting",
            })
            rec = repo.get_match("m1")
            self.assertEqual(rec["post_processing_status"], "queued")
            self.assertEqual(rec["post_processing_stage"], "Waiting")

            updated = repo.update_match_fields("m1", {
                "post_processing_status": "processing",
                "post_processing_stage": "Generating 720p preview",
            })
            self.assertEqual(updated["post_processing_status"], "processing")
            self.assertEqual(updated["post_processing_stage"], "Generating 720p preview")

            self.assertIn("post_processing_status", DynamoDBRepository._UPDATABLE_FIELDS)
            self.assertIn("post_processing_stage", DynamoDBRepository._UPDATABLE_FIELDS)


class TestVideoUtilsHardening(unittest.TestCase):
    def test_is_mp4_faststart_local_and_extended_boxes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fast_path = os.path.join(tmp, "fast.mp4")
            with open(fast_path, "wb") as f:
                f.write(_make_box(b"ftyp", b"isom" + b"\x00" * 8))
                f.write(_make_box(b"moov", b"\x00" * 16))
                f.write(_make_box(b"mdat", b"\x00" * 64))
            self.assertTrue(is_mp4_faststart(fast_path))

            slow_path = os.path.join(tmp, "slow.mp4")
            with open(slow_path, "wb") as f:
                f.write(_make_box(b"ftyp", b"isom" + b"\x00" * 8))
                f.write(_make_box(b"free", b"\x00" * 8, extended=True))
                f.write(_make_box(b"mdat", b"\x00" * 64, extended=True))
                f.write(_make_box(b"moov", b"\x00" * 16))
            self.assertFalse(is_mp4_faststart(slow_path))

            bad_path = os.path.join(tmp, "bad.mkv")
            with open(bad_path, "wb") as f:
                f.write(b"\x1a\x45\xdf\xa3" + b"\x00" * 32)
            self.assertIsNone(is_mp4_faststart(bad_path))
            self.assertIsNone(is_mp4_faststart(os.path.join(tmp, "missing.mp4")))

    def test_is_mp4_faststart_http_range_requests(self):
        payload = (
            _make_box(b"ftyp", b"isom" + b"\x00" * 8)
            + _make_box(b"free", b"\x00" * 80000)
            + _make_box(b"moov", b"\x00" * 32)
            + _make_box(b"mdat", b"\x00" * 200000)
        )
        range_headers = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get("Range")
                range_headers.append(rng)
                if rng and rng.startswith("bytes="):
                    start_s, end_s = rng.replace("bytes=", "").split("-")
                    start = int(start_s)
                    end = min(int(end_s), len(payload) - 1)
                    body = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/video.mp4"
            self.assertTrue(is_mp4_faststart(url))
            self.assertGreaterEqual(len(range_headers), 2)
            self.assertTrue(all(h and h.startswith("bytes=") for h in range_headers))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    @patch("subprocess.run")
    def test_generate_frame_thumbnail_supports_url_and_timeout(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp:
            out_jpg = os.path.join(tmp, "thumb.jpg")

            def _create_thumb(cmd, **kwargs):
                with open(out_jpg, "wb") as f:
                    f.write(b"jpeg")
                self.assertEqual(kwargs.get("timeout"), 30)
                return MagicMock(returncode=0)

            mock_run.side_effect = _create_thumb
            url = "https://example.s3.amazonaws.com/uploads/m1.mp4?sig=123"
            self.assertTrue(generate_frame_thumbnail(url, out_jpg, timestamp=4.5))

            cmd = mock_run.call_args[0][0]
            self.assertIn("-reconnect", cmd)
            self.assertIn("-reconnect_streamed", cmd)
            self.assertIn("-reconnect_delay_max", cmd)
            self.assertLess(cmd.index("-ss"), cmd.index("-i"))
            self.assertLess(cmd.index("-reconnect"), cmd.index("-i"))

    def test_optimize_video_for_faststart_cancel_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = os.path.join(tmp, "raw.mp4")
            with open(vid, "wb") as f:
                f.write(b"data")
            cancel_ev = threading.Event()
            cancel_ev.set()
            self.assertFalse(optimize_video_for_faststart(vid, cancel_event=cancel_ev))


class TestRenderAdapterCheckpointing(unittest.TestCase):
    def test_part_commands_include_mp4_format(self):
        card_cmd = build_ffmpeg_card_cmd("c.png", 2.0, 1280, 720, "libx264", [], "bt709", "bt709", "bt709", "30", "c.mp4.part")
        self.assertEqual(card_cmd[-3:], ["-f", "mp4", "c.mp4.part"])
        clip_cmd = build_ffmpeg_clip_cmd(0, 2, "in.mp4", None, 1280, 720, "libx264", [], "bt709", "bt709", "bt709", "30", "k.mp4.part")
        self.assertEqual(clip_cmd[-3:], ["-f", "mp4", "k.mp4.part"])
        concat_cmd = build_ffmpeg_concat_cmd("list.txt", "out.mp4.part")
        self.assertEqual(concat_cmd[-3:], ["-f", "mp4", "out.mp4.part"])

    @patch("app.render_adapter.extract_video_metadata", return_value={"duration": 10.0})
    @patch("app.render_adapter.probe_video_stream_info", return_value={
        "width": 1280, "height": 720, "output_fps": "30",
        "color_space": "bt709", "color_trc": "bt709", "color_primaries": "bt709", "is_hdr": False,
    })
    @patch("subprocess.Popen")
    def test_pause_preserves_checkpoints_and_resume_skips_completed_segments(self, mock_popen, _mock_probe, _mock_meta):
        with tempfile.TemporaryDirectory() as tmp:
            db = SQLiteRepository(os.path.join(tmp, "meta.db"))
            storage = MagicMock()
            storage.bucket_name = None
            storage.base_dir = tmp
            work_dir = os.path.join(tmp, "work", "renders")

            match_id = "m_resume"
            render_id = "r_resume"
            raw_path = os.path.join(tmp, "uploads", f"{match_id}.mp4")
            os.makedirs(os.path.dirname(raw_path), exist_ok=True)
            with open(raw_path, "wb") as f:
                f.write(b"raw")

            m = Match(
                id=match_id,
                name="Resume Match",
                player1="A",
                player2="B",
                video_filename=f"{match_id}.mp4",
                events=[
                    Event(start=0.0, end=2.0, winner="A", isHighlight=True),
                    Event(start=3.0, end=5.0, winner="B", isHighlight=True),
                ],
                renders=[RenderJob(id=render_id, type="highlights", options=RenderOptions(highlights_only=True, include_game_cards=False, include_scoreboard=False), status="queued", progress=0)],
            )
            db.create_match(m.model_dump())

            pause_flag = {"paused": False}
            rendered_outputs = []

            def _fake_popen_pause(cmd, **kwargs):
                out_path = cmd[-1]
                rendered_outputs.append(out_path)
                with open(out_path, "wb") as f:
                    f.write(b"segment-bytes")
                p = MagicMock()
                def _wait_and_pause(timeout=None):
                    pause_flag["paused"] = True
                    return 0
                p.wait.side_effect = _wait_and_pause
                p.poll.return_value = 0
                p.pid = 999999
                return p

            mock_popen.side_effect = _fake_popen_pause
            res1 = execute_render_job(
                match_id, render_id, db, storage,
                should_pause_fn=lambda: pause_flag["paused"],
                work_dir=work_dir,
            )
            self.assertEqual(res1, "paused")
            self.assertTrue(rendered_outputs[0].endswith("clip_event_0.mp4.part"))

            render_temp_dir = os.path.join(work_dir, f"{match_id}_{render_id}")
            self.assertTrue(os.path.exists(os.path.join(render_temp_dir, "clip_event_0.mp4")))
            stale_part = os.path.join(render_temp_dir, "clip_event_1.mp4.part")
            with open(stale_part, "wb") as f:
                f.write(b"corrupt")

            rec1 = db.get_match(match_id)
            r1 = rec1["renders"][0]
            self.assertEqual(r1["status"], "pending")
            self.assertEqual(r1["stage"], "Paused for restart (will resume automatically)")
            self.assertGreaterEqual(r1["progress"], 20)

            resumed_outputs = []

            def _fake_popen_resume(cmd, **kwargs):
                out_path = cmd[-1]
                resumed_outputs.append(out_path)
                with open(out_path, "wb") as f:
                    f.write(b"final-bytes")
                p = MagicMock()
                p.wait.return_value = 0
                p.poll.return_value = 0
                p.pid = 999999
                return p

            mock_popen.side_effect = _fake_popen_resume
            res2 = execute_render_job(match_id, render_id, db, storage, work_dir=work_dir)
            self.assertEqual(res2, "completed")
            self.assertFalse(any("clip_event_0" in o for o in resumed_outputs))
            self.assertTrue(any(o.endswith("clip_event_1.mp4.part") for o in resumed_outputs))
            self.assertTrue(any(o.endswith(".mp4.part") and "renders" in o for o in resumed_outputs))
            self.assertFalse(os.path.exists(render_temp_dir))

    def test_run_cancellable_cmd_terminates_fast(self):
        cancel = {"flag": False}

        def _trigger():
            time.sleep(0.2)
            cancel["flag"] = True

        t = threading.Thread(target=_trigger, daemon=True)
        t.start()
        start = time.monotonic()
        with self.assertRaises(InterruptedError):
            run_cancellable_cmd(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                "r_fast_cancel",
                should_cancel_fn=lambda: cancel["flag"],
            )
        elapsed = time.monotonic() - start
        t.join(timeout=2.0)
        self.assertLess(elapsed, 2.5)


class TestWorkerRunner(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tt_worker_test_")
        self.db_path = os.path.join(self.tmpdir, "meta.db")
        self.db = SQLiteRepository(db_path=self.db_path)
        self.job_repo = SQLiteJobRepository(db_path=self.db_path)
        self.work_dir = os.path.join(self.tmpdir, "work")
        self.storage = MagicMock()
        self.storage.bucket_name = "test-bucket"
        self.storage.get_download_url.return_value = "https://s3.example/uploads/m1.mp4"
        self.storage.upload_file.return_value = True
        self.runner = WorkerRunner(
            db_repo=self.db,
            storage_provider=self.storage,
            job_repo=self.job_repo,
            worker_id="test-worker",
            work_dir=self.work_dir,
            heartbeat_interval=0.2,
            monitor_interval=0.1,
        )

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @patch("app.render_adapter.extract_video_metadata", return_value={"duration": 8.0})
    @patch("app.render_adapter.probe_video_stream_info", return_value={
        "width": 1280, "height": 720, "output_fps": "30",
        "color_space": "bt709", "color_trc": "bt709", "color_primaries": "bt709", "is_hdr": False,
    })
    @patch("subprocess.Popen")
    def test_worker_sigterm_pause_not_cancelled_and_resumes_cleanly(self, mock_popen, _mock_probe, _mock_meta):
        """Non-mocked integration test: WorkerRunner.handle_render_job + real execute_render_job."""
        import subprocess as _sp

        self.storage.bucket_name = None
        self.storage.base_dir = self.tmpdir
        match_id = "m_sigterm"
        render_id = "r_sigterm"
        raw_path = os.path.join(self.tmpdir, "uploads", f"{match_id}.mp4")
        os.makedirs(os.path.dirname(raw_path), exist_ok=True)
        with open(raw_path, "wb") as f:
            f.write(b"raw")

        m = Match(
            id=match_id,
            name="Sigterm Match",
            player1="A",
            player2="B",
            video_filename=f"{match_id}.mp4",
            events=[
                Event(start=0.0, end=2.0, winner="A", isHighlight=True),
                Event(start=3.0, end=5.0, winner="B", isHighlight=True),
            ],
            renders=[
                RenderJob(
                    id=render_id,
                    type="highlights",
                    options=RenderOptions(highlights_only=True, include_game_cards=False, include_scoreboard=False),
                    status="queued",
                    progress=0,
                )
            ],
        )
        self.db.create_match(m.model_dump())
        job = self.job_repo.enqueue_job("render", match_id, render_id=render_id, dedup_key=f"render:{render_id}")

        seen_first = []

        def _fake_popen_first(cmd, **kwargs):
            out_path = cmd[-1]
            seen_first.append(out_path)
            p = MagicMock()
            p.pid = 999999
            if "clip_event_0" in out_path:
                with open(out_path, "wb") as f:
                    f.write(b"seg0")
                p.wait.return_value = 0
                p.poll.return_value = 0
                return p

            # Segment 1: simulate SIGTERM arriving mid-encode, wait until monitor thread observes it
            terminated = {"yes": False}
            calls = {"n": 0}

            def _wait_mid_seg(timeout=None):
                calls["n"] += 1
                if terminated["yes"]:
                    return -15
                if calls["n"] == 1:
                    self.runner._shutdown_requested = True
                    raise _sp.TimeoutExpired(cmd, timeout or 0.5)
                time.sleep(0.15)
                raise _sp.TimeoutExpired(cmd, timeout or 0.5)

            def _term():
                terminated["yes"] = True

            p.wait.side_effect = _wait_mid_seg
            p.poll.side_effect = lambda: -15 if terminated["yes"] else None
            p.terminate.side_effect = _term
            return p

        mock_popen.side_effect = _fake_popen_first
        claimed = self.job_repo.claim_next_job("test-worker")
        outcome = self.runner.handle_render_job(claimed)

        # Must be paused (NOT cancelled!) and attempts must stay 0
        self.assertEqual(outcome, "paused")
        j_after = self.job_repo.get_job(job["job_id"])
        self.assertEqual(j_after["status"], "queued")
        self.assertEqual(j_after["attempts"], 0)
        self.assertFalse(j_after["cancel_requested"])

        r_after = self.db.get_match(match_id)["renders"][0]
        self.assertEqual(r_after["status"], "pending")
        self.assertEqual(r_after["stage"], "Paused for restart (will resume automatically)")

        render_temp_dir = os.path.join(self.work_dir, "renders", f"{match_id}_{render_id}")
        self.assertTrue(os.path.exists(os.path.join(render_temp_dir, "clip_event_0.mp4")))
        self.assertFalse(os.path.exists(os.path.join(render_temp_dir, "clip_event_1.mp4.part")))

        # Resume on next worker startup: skips clip_event_0 and finishes cleanly
        self.runner._shutdown_requested = False
        seen_resume = []

        def _fake_popen_resume(cmd, **kwargs):
            out_path = cmd[-1]
            seen_resume.append(out_path)
            with open(out_path, "wb") as f:
                f.write(b"ok")
            p = MagicMock()
            p.pid = 999999
            p.wait.return_value = 0
            p.poll.return_value = 0
            return p

        mock_popen.side_effect = _fake_popen_resume
        claimed2 = self.job_repo.claim_next_job("test-worker")
        outcome2 = self.runner.handle_render_job(claimed2)
        self.assertEqual(outcome2, "completed")
        self.assertFalse(any("clip_event_0" in o for o in seen_resume))
        self.assertTrue(any("clip_event_1" in o for o in seen_resume))
        self.assertEqual(self.job_repo.get_job(job["job_id"])["status"], "completed")
        self.assertEqual(self.db.get_match(match_id)["renders"][0]["status"], "completed")

    @patch("app.worker.execute_render_job")
    def test_handle_render_job_missing_render_and_lease_lost(self, mock_exec):
        # Missing match/render fails immediately without retry
        j_missing = self.job_repo.enqueue_job("render", "no_match", render_id="no_render", max_attempts=3)
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "failed")
        self.assertEqual(self.job_repo.get_job(j_missing["job_id"])["status"], "failed")
        self.assertEqual(self.job_repo.get_job(j_missing["job_id"])["attempts"], 0)
        mock_exec.assert_not_called()

        # Lease lost skips DB/job mutation and does not delete checkpoints
        m = Match(
            id="m_ll",
            name="LL",
            player1="A",
            player2="B",
            video_filename="u/m_ll.mp4",
            renders=[RenderJob(id="r_ll", status="rendering", progress=50, stage="New owner active")],
        )
        self.db.create_match(m.model_dump())
        render_temp_dir = os.path.join(self.work_dir, "renders", "m_ll_r_ll")
        os.makedirs(render_temp_dir, exist_ok=True)
        j_ll = self.job_repo.enqueue_job("render", "m_ll", render_id="r_ll")
        claimed = self.job_repo.claim_next_job("test-worker")

        mock_exec.return_value = "lease_lost"
        res = self.runner.handle_render_job(claimed, mon_state={"reason": "lease_lost"})
        self.assertEqual(res, "lease_lost")
        self.assertTrue(os.path.exists(render_temp_dir))
        self.assertEqual(self.db.get_match("m_ll")["renders"][0]["stage"], "New owner active")
        self.assertEqual(self.job_repo.get_job(j_ll["job_id"])["status"], "running")

    @patch("app.worker.extract_video_metadata", return_value={"fps": 60.0, "duration": 100.0, "width": 1920, "height": 1080})
    @patch("app.worker.is_mp4_faststart", return_value=True)
    def test_post_upload_skips_s3_download_when_faststart(self, _mock_fs, _mock_meta):
        m = Match(id="m_fs", name="Fast", player1="A", player2="B", video_filename="u/m_fs.mp4")
        self.db.create_match(m.model_dump())
        job = self.job_repo.enqueue_job("post_upload", "m_fs", dedup_key="post_upload:m_fs")

        self.assertTrue(self.runner.run_once())
        self.storage.download_file.assert_not_called()
        self.storage.upload_file.assert_not_called()

        updated_match = self.db.get_match("m_fs")
        self.assertEqual(updated_match["post_processing_status"], "queued")
        self.assertEqual(updated_match["post_processing_stage"], "Previews queued")
        self.assertEqual(updated_match["height"], 1080)
        self.assertEqual(self.job_repo.get_job(job["job_id"])["status"], "completed")

        preview_jobs = self.job_repo.list_jobs(job_type="preview", match_id="m_fs")
        self.assertEqual(len(preview_jobs), 1)
        self.assertEqual(preview_jobs[0]["status"], "queued")

    @patch("app.worker.extract_video_metadata", return_value={"fps": 30.0, "duration": 20.0, "width": 640, "height": 480})
    @patch("app.worker.optimize_video_for_faststart", return_value=True)
    @patch("app.worker.is_mp4_faststart", return_value=False)
    def test_post_upload_optimizes_slow_s3_and_skips_preview_for_480p(self, _mock_fs, mock_opt, _mock_meta):
        m = Match(id="m_480", name="SD", player1="A", player2="B", video_filename="u/m_480.mp4")
        self.db.create_match(m.model_dump())
        job = self.job_repo.enqueue_job("post_upload", "m_480", dedup_key="post_upload:m_480")

        def _fake_download(_key, dest):
            with open(dest, "wb") as f:
                f.write(b"video")
            return True

        self.storage.download_file.side_effect = _fake_download
        self.assertTrue(self.runner.run_once())
        mock_opt.assert_called_once()
        self.storage.upload_file.assert_called_once()
        self.assertEqual(self.job_repo.get_job(job["job_id"])["status"], "completed")
        self.assertEqual(self.job_repo.list_jobs(job_type="preview", match_id="m_480"), [])
        self.assertEqual(self.db.get_match("m_480")["post_processing_status"], "completed")
        self.assertEqual(self.db.get_match("m_480")["post_processing_stage"], "Complete")
        self.assertFalse(os.path.exists(os.path.join(self.work_dir, "post_upload", "m_480.mp4")))

    @patch("app.worker.generate_preview")
    def test_preview_preserves_final_720_when_preempted_during_480p(self, mock_gen):
        m = Match(
            id="m_prev",
            name="Prev",
            player1="A",
            player2="B",
            video_filename="u/m_prev.mp4",
            height=1080,
        )
        self.db.create_match(m.model_dump())
        prev_job = self.job_repo.enqueue_job("preview", "m_prev", dedup_key="preview:m_prev")

        def _gen_720_then_preempt_480(_src, out_path, target_height=720, cancel_event=None):
            if target_height == 720:
                with open(out_path, "wb") as f:
                    f.write(b"720p-bytes")
                return True
            self.assertEqual(target_height, 480)
            self.assertTrue(out_path.endswith("_480p.mp4.part"))
            self.job_repo.enqueue_job("render", "m_other", render_id="r_pri", dedup_key="render:r_pri")
            self.assertTrue(cancel_event.wait(timeout=2.0))
            return False

        mock_gen.side_effect = _gen_720_then_preempt_480
        claimed = self.job_repo.claim_next_job("test-worker")
        self.assertEqual(claimed["job_id"], prev_job["job_id"])
        outcome = self.runner.handle_preview_job(claimed)
        self.assertEqual(outcome, "paused")
        after = self.job_repo.get_job(prev_job["job_id"])
        self.assertEqual(after["status"], "queued")
        self.assertEqual(after["attempts"], 0)
        # final_720 preserved for fast 480p generation on resume
        self.assertTrue(os.path.exists(os.path.join(self.work_dir, "previews", "m_prev_720p.mp4")))

    def test_reclaim_stale_marks_failed_render_in_db(self):
        m = Match(
            id="m_stale",
            name="Stale",
            player1="A",
            player2="B",
            video_filename="u/m_stale.mp4",
            renders=[RenderJob(id="r_stale", status="rendering", progress=40, stage="Encoding")],
        )
        self.db.create_match(m.model_dump())
        j = self.job_repo.enqueue_job("render", "m_stale", render_id="r_stale", max_attempts=1)
        self.job_repo.claim_next_job("dead-worker", lease_seconds=90)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.job_repo._open_connection() as conn:
            conn.execute(
                "UPDATE jobs SET lease_until = ?, heartbeat_at = ? WHERE job_id = ?",
                (old_ts, old_ts, j["job_id"]),
            )

        reclaimed = self.runner.reclaim_stale()
        self.assertEqual(len(reclaimed), 1)
        self.assertEqual(reclaimed[0]["reclaimed_action"], "failed")
        rec = self.db.get_match("m_stale")
        self.assertEqual(rec["renders"][0]["status"], "failed")

    def test_cleanup_abandoned_work_dirs_preserves_active_and_recent(self):
        active_render_dir = os.path.join(self.work_dir, "renders", "m_active_r_active")
        abandoned_render_dir = os.path.join(self.work_dir, "renders", "m_old_r_old")
        recent_render_dir = os.path.join(self.work_dir, "renders", "m_recent_r_recent")
        abandoned_prev_file = os.path.join(self.work_dir, "previews", "m_old_720p.mp4.part")
        active_post_file = os.path.join(self.work_dir, "post_upload", "m_post_active.mp4.part")

        for d in (active_render_dir, abandoned_render_dir, recent_render_dir):
            os.makedirs(d, exist_ok=True)
        for f in (abandoned_prev_file, active_post_file):
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as fp:
                fp.write(b"x")

        old_time = time.time() - (30 * 3600)
        for p in (active_render_dir, abandoned_render_dir, abandoned_prev_file, active_post_file):
            os.utime(p, (old_time, old_time))

        self.job_repo.enqueue_job("render", "m_active", render_id="r_active")
        self.job_repo.enqueue_job("post_upload", "m_post_active")

        removed = cleanup_abandoned_work_dirs(self.work_dir, self.job_repo, max_age_hours=24.0)
        self.assertIn(abandoned_render_dir, removed)
        self.assertIn(abandoned_prev_file, removed)
        self.assertTrue(os.path.exists(active_render_dir))
        self.assertTrue(os.path.exists(active_post_file))
        self.assertTrue(os.path.exists(recent_render_dir))
        self.assertFalse(os.path.exists(abandoned_render_dir))
        self.assertFalse(os.path.exists(abandoned_prev_file))

    @patch("app.worker.execute_render_job")
    def test_handle_render_job_paused_cancelled_permanent_retry_and_cancel_race(self, mock_exec):
        m = Match(
            id="m_rnd",
            name="Rnd",
            player1="A",
            player2="B",
            video_filename="u/m_rnd.mp4",
            renders=[
                RenderJob(id="r_p", status="queued", progress=30),
                RenderJob(id="r_c", status="queued", progress=10),
                RenderJob(id="r_perm", status="queued", progress=0, error="No events logged for this match."),
                RenderJob(id="r_trans", status="queued", progress=25, error="transient network error"),
                RenderJob(id="r_race", status="rendering", progress=45),
            ],
        )
        self.db.create_match(m.model_dump())

        # 1. Paused -> released with attempts=0
        mock_exec.return_value = "paused"
        jp = self.job_repo.enqueue_job("render", "m_rnd", render_id="r_p", max_attempts=3)
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "paused")
        self.assertEqual(self.job_repo.get_job(jp["job_id"])["status"], "queued")
        self.assertEqual(self.job_repo.get_job(jp["job_id"])["attempts"], 0)
        self.job_repo.request_cancel(job_id=jp["job_id"])

        # 2. Cancelled -> status='cancelled'
        mock_exec.return_value = "cancelled"
        jc = self.job_repo.enqueue_job("render", "m_rnd", render_id="r_c", max_attempts=3)
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "cancelled")
        self.assertEqual(self.job_repo.get_job(jc["job_id"])["status"], "cancelled")

        # 3. Permanent error -> failed immediately without retry
        mock_exec.return_value = "failed"
        jperm = self.job_repo.enqueue_job("render", "m_rnd", render_id="r_perm", max_attempts=3)
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "failed")
        self.assertEqual(self.job_repo.get_job(jperm["job_id"])["status"], "failed")
        self.assertEqual(self.job_repo.get_job(jperm["job_id"])["attempts"], 0)

        # 4. Transient error -> requeued once incrementing attempts, then failed on final attempt
        jtr = self.job_repo.enqueue_job("render", "m_rnd", render_id="r_trans", max_attempts=2)
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "requeued")
        self.assertEqual(self.job_repo.get_job(jtr["job_id"])["attempts"], 1)
        self.assertEqual(self.job_repo.get_job(jtr["job_id"])["status"], "queued")
        self.assertEqual(self.runner.handle_render_job(self.job_repo.claim_next_job("test-worker")), "failed")
        self.assertEqual(self.job_repo.get_job(jtr["job_id"])["status"], "failed")

        # 5. Cancel races right as worker pauses and calls release_job -> syncs render to failed/Cancelled
        jrace = self.job_repo.enqueue_job("render", "m_rnd", render_id="r_race", max_attempts=3)
        claimed_race = self.job_repo.claim_next_job("test-worker")

        def _exec_pause_with_cancel(*args, **kwargs):
            self.job_repo.request_cancel(job_id=jrace["job_id"])
            return "paused"

        mock_exec.side_effect = _exec_pause_with_cancel
        self.assertEqual(self.runner.handle_render_job(claimed_race), "cancelled")
        self.assertEqual(self.job_repo.get_job(jrace["job_id"])["status"], "cancelled")
        r_race = [r for r in self.db.get_match("m_rnd")["renders"] if r["id"] == "r_race"][0]
        self.assertEqual(r_race["status"], "failed")
        self.assertEqual(r_race["stage"], "Cancelled")


if __name__ == "__main__":
    unittest.main()
