import io
import os
import tempfile
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.database import SQLiteRepository
from app.models import Match, RenderJob, YouTubeUploadInfo
from app.storage import LocalStorageProvider
from app.youtube_uploader import (
    ACTIVE_YOUTUBE_UPLOADS,
    CANCELLED_YOUTUBE_UPLOADS,
    YouTubeUploadError,
    _iter_fixed_chunks,
    _sanitize_tags,
    cancel_youtube_upload,
    exchange_google_auth_code,
    execute_youtube_upload,
    initiate_resumable_upload,
)


@pytest.fixture
def isolated_env(monkeypatch):
    """Provides isolated SQLite DB + LocalStorageProvider wired into app.main."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        storage_dir = os.path.join(tmpdir, "storage")
        test_db = SQLiteRepository(db_path=db_path)
        test_storage = LocalStorageProvider(base_dir=storage_dir)

        monkeypatch.setattr(main_mod, "db", test_db)
        monkeypatch.setattr(main_mod, "storage", test_storage)
        monkeypatch.setenv("DISABLE_AUTH", "true")
        monkeypatch.delenv("ALLOWED_BETA_EMAILS", raising=False)
        ACTIVE_YOUTUBE_UPLOADS.clear()
        CANCELLED_YOUTUBE_UPLOADS.clear()

        yield {
            "client": TestClient(main_mod.app),
            "db": test_db,
            "storage": test_storage,
            "tmpdir": tmpdir,
        }

        ACTIVE_YOUTUBE_UPLOADS.clear()
        CANCELLED_YOUTUBE_UPLOADS.clear()


def _seed_completed_render(db_repo, storage_provider, owner="dev@local", content=b"A" * 600_000):
    render_job = RenderJob(
        id="render_yt_1",
        type="highlights",
        label="Highlights Reel",
        filename="dev/render_yt_1.mp4",
        status="completed",
        progress=100,
        stage="Completed",
    )
    match = Match(
        id="match_yt_1",
        name="Club Open Finals",
        player1="Alice",
        player2="Bob",
        owner_username=owner,
        renders=[render_job],
    )
    db_repo.create_match(match.model_dump())
    storage_provider.upload_fileobj(io.BytesIO(content), f"renders/{render_job.filename}")
    return match, render_job


class _FakeS3Body:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def iter_chunks(self, chunk_size=1024):
        for c in self._chunks:
            yield c

    def close(self):
        self.closed = True


def test_sanitize_tags_cleans_and_caps_length():
    tags = _sanitize_tags(["  <ping pong> ", "Ping Pong", "table tennis", "", "a" * 500])
    assert tags == ["ping pong", "table tennis"]


def test_iter_fixed_chunks_supports_s3_body_and_closes():
    body = _FakeS3Body([b"abcd", b"efgh", b"ij"])
    chunks = list(_iter_fixed_chunks({"body": body}, chunk_size=4))
    assert chunks == [b"abcd", b"efgh", b"ij"]
    assert body.closed is True


def test_iter_fixed_chunks_supports_local_iterator():
    chunks = list(_iter_fixed_chunks({"iter": iter([b"123", b"45678", b"9"])}, chunk_size=4))
    assert chunks == [b"1234", b"5678", b"9"]


def test_auth_config_reports_youtube_modes(isolated_env, monkeypatch):
    client = isolated_env["client"]

    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    res = client.get("/api/auth/config")
    assert res.status_code == 200
    assert res.json()["youtube_upload_enabled"] is False
    assert res.json()["youtube_auth_mode"] == "token"

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id-123")
    res = client.get("/api/auth/config")
    assert res.json()["youtube_upload_enabled"] is True
    assert res.json()["youtube_auth_mode"] == "token"

    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret-456")
    res = client.get("/api/auth/config")
    assert res.json()["youtube_upload_enabled"] is True
    assert res.json()["youtube_auth_mode"] == "code"


def test_exchange_google_auth_code_success_and_errors(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid-1")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec-1")

    def fake_transport(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        assert "grant_type=authorization_code" in body
        assert "redirect_uri=postmessage" in body
        if "code=good-code" in body:
            return httpx.Response(200, json={"access_token": "ya29.fresh-token", "expires_in": 3600})
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})

    real_client = httpx.Client
    with patch("app.youtube_uploader.httpx.Client", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport))):
        token = exchange_google_auth_code("good-code")
        assert token == "ya29.fresh-token"

        with pytest.raises(YouTubeUploadError) as exc_info:
            exchange_google_auth_code("bad-code")
        assert exc_info.value.status_code == 401
        assert exc_info.value.reason == "invalid_grant"


def test_initiate_resumable_upload_handles_success_and_api_errors():
    def fake_transport(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        if auth == "Bearer quota-token":
            return httpx.Response(
                403,
                json={"error": {"message": "Quota exceeded", "errors": [{"reason": "quotaExceeded"}]}},
            )
        if auth == "Bearer no-channel-token":
            return httpx.Response(
                403,
                json={"error": {"message": "Signup required", "errors": [{"reason": "youtubeSignupRequired"}]}},
            )
        assert request.headers["X-Upload-Content-Length"] == "1024"
        return httpx.Response(200, headers={"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=sess123"})

    real_client = httpx.Client
    with patch("app.youtube_uploader.httpx.Client", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport))):
        url = initiate_resumable_upload(
            access_token="valid-token",
            title="Match Highlights",
            description="Great rally",
            privacy_status="unlisted",
            total_size=1024,
        )
        assert "upload_id=sess123" in url

        with pytest.raises(YouTubeUploadError) as quota_err:
            initiate_resumable_upload("quota-token", "T", "", "unlisted", 1024)
        assert quota_err.value.status_code == 429
        assert "quota" in quota_err.value.message.lower()

        with pytest.raises(YouTubeUploadError) as channel_err:
            initiate_resumable_upload("no-channel-token", "T", "", "unlisted", 1024)
        assert channel_err.value.status_code == 403
        assert "youtube channel" in channel_err.value.message.lower()


def test_execute_youtube_upload_multichunk_and_retry(isolated_env):
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    payload = b"01234567" * 100_000  # 800,000 bytes
    match, render_job = _seed_completed_render(db_repo, storage, content=payload)

    received_ranges = []
    attempts_for_chunk_1 = {"count": 0}
    received_bytes = bytearray()

    def fake_transport(request: httpx.Request) -> httpx.Response:
        cr = request.headers["Content-Range"]
        received_ranges.append(cr)
        if cr == f"bytes */{len(payload)}":
            # Nothing committed yet before retry
            return httpx.Response(308)
        if cr.startswith("bytes 0-") and attempts_for_chunk_1["count"] == 0:
            attempts_for_chunk_1["count"] += 1
            return httpx.Response(503, text="Temporary backend failure")

        received_bytes.extend(request.content)
        end_byte = int(cr.split("-")[1].split("/")[0])
        if end_byte + 1 < len(payload):
            return httpx.Response(308, headers={"Range": f"bytes=0-{end_byte}"})
        return httpx.Response(
            200,
            json={"id": "ytVideo999", "status": {"privacyStatus": "private"}},
        )

    real_client = httpx.Client
    with patch("app.youtube_uploader.time.sleep", return_value=None), patch(
        "app.youtube_uploader.httpx.Client",
        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport)),
    ):
        execute_youtube_upload(
            match_id=match.id,
            render_id=render_job.id,
            remote_key=f"renders/{render_job.filename}",
            upload_url="https://upload.example/resumable/session",
            total_size=len(payload),
            db_repo=db_repo,
            storage_provider=storage,
            chunk_size=262_144,  # 256 KB
        )

    assert bytes(received_bytes) == payload
    assert len(received_ranges) == 6  # 1 failed 503 + 1 offset probe + 4 successful chunks (3 x 256KB + remainder)

    saved_match = Match.model_validate(db_repo.get_match(match.id))
    yt = saved_match.renders[0].youtube_upload
    assert yt is not None
    assert yt.status == "completed"
    assert yt.progress == 100
    assert yt.video_id == "ytVideo999"
    assert yt.video_url == "https://www.youtube.com/watch?v=ytVideo999"
    assert yt.studio_url == "https://studio.youtube.com/video/ytVideo999/edit"
    assert yt.privacy_status == "private"
    # Verify no secret token or upload session URL is persisted anywhere in match record
    raw_dump = str(db_repo.get_match(match.id))
    assert "resumable/session" not in raw_dump


def test_upload_endpoint_end_to_end_token_and_code_modes(isolated_env):
    client = isolated_env["client"]
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    match, render_job = _seed_completed_render(db_repo, storage, content=b"Z" * 1024)

    with patch("app.youtube_uploader.initiate_resumable_upload", return_value="https://upload.example/s1") as mock_init, \
         patch("app.youtube_uploader.execute_youtube_upload") as mock_exec:
        res = client.post(
            f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
            json={
                "title": "Club Open Finals - Highlights",
                "description": "Alice vs Bob",
                "privacy_status": "unlisted",
                "access_token": "ya29.ephemeral-token",
            },
        )
        assert res.status_code == 202
        body = res.json()
        assert body["youtube_upload"]["status"] == "uploading"
        assert body["youtube_upload"]["title"] == "Club Open Finals - Highlights"
        mock_init.assert_called_once()
        mock_exec.assert_called_once()

        # Duplicate upload while still uploading should return 409 Conflict
        dup = client.post(
            f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
            json={
                "title": "Duplicate",
                "description": "",
                "privacy_status": "private",
                "access_token": "ya29.ephemeral-token",
            },
        )
        assert dup.status_code == 409

    # Cancel upload and verify status flips to cancelled
    cancel_res = client.post(f"/api/matches/{match.id}/renders/{render_job.id}/youtube/cancel")
    assert cancel_res.status_code == 200
    ACTIVE_YOUTUBE_UPLOADS.clear()

    # Now verify Code Model (auth_code) exchanges code and starts upload
    with patch("app.youtube_uploader.exchange_google_auth_code", return_value="ya29.from-code") as mock_exch, \
         patch("app.youtube_uploader.initiate_resumable_upload", return_value="https://upload.example/s2"), \
         patch("app.youtube_uploader.execute_youtube_upload"):
        res2 = client.post(
            f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
            json={
                "title": "Retry via Code Flow",
                "description": "",
                "privacy_status": "public",
                "auth_code": "4/0A-auth-code",
            },
        )
        assert res2.status_code == 202
        mock_exch.assert_called_once_with("4/0A-auth-code")


def test_upload_endpoint_validation_and_multi_tenant_isolation(isolated_env, monkeypatch):
    client = isolated_env["client"]
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    match, render_job = _seed_completed_render(db_repo, storage, owner="alice@example.com")

    # Missing auth credentials
    res = client.post(
        f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
        json={"title": "No Auth", "description": "", "privacy_status": "unlisted"},
    )
    assert res.status_code == 400

    # Non-completed render rejected
    pending_render = RenderJob(
        id="render_pending",
        status="rendering",
        label="Still Rendering",
    )
    match.renders.append(pending_render)
    db_repo.update_match_fields(match.id, {"renders": [r.model_dump() for r in match.renders]})

    res_pending = client.post(
        f"/api/matches/{match.id}/renders/{pending_render.id}/youtube",
        json={"title": "Pending", "description": "", "privacy_status": "unlisted", "access_token": "tok"},
    )
    assert res_pending.status_code == 400

    # Enforce multi-tenant owner check when auth is enabled
    monkeypatch.setenv("DISABLE_AUTH", "false")
    monkeypatch.setenv("ALLOWED_BETA_EMAILS", "alice@example.com,bob@example.com")
    with patch("app.auth.verify_google_id_token", return_value={"email": "bob@example.com", "name": "Bob", "sub": "bob-sub"}):
        res_forbidden = client.post(
            f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
            headers={"Authorization": "Bearer bob-id-token"},
            json={"title": "Unauthorized", "description": "", "privacy_status": "unlisted", "access_token": "tok"},
        )
        assert res_forbidden.status_code == 403


def test_startup_cleanup_marks_interrupted_youtube_uploads_failed(isolated_env):
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    match, render_job = _seed_completed_render(db_repo, storage)
    render_job.youtube_upload = YouTubeUploadInfo(
        status="uploading",
        progress=42,
        stage="Uploading to YouTube",
        title="Mid-flight video",
    )
    db_repo.update_match_fields(match.id, {"renders": [render_job.model_dump()]})

    main_mod.cleanup_interrupted_renders_on_startup()

    reloaded = Match.model_validate(db_repo.get_match(match.id))
    yt = reloaded.renders[0].youtube_upload
    assert yt is not None
    assert yt.status == "failed"
    assert "restart" in (yt.error or "").lower()


def test_cancel_youtube_upload_stops_streaming_loop(isolated_env):
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    payload = b"X" * 600_000
    match, render_job = _seed_completed_render(db_repo, storage, content=payload)

    chunks_sent = {"count": 0}

    def fake_transport(request: httpx.Request) -> httpx.Response:
        chunks_sent["count"] += 1
        # Cancel after first chunk is uploaded
        assert cancel_youtube_upload(match.id, render_job.id, db_repo) is True
        return httpx.Response(308)

    real_client = httpx.Client
    with patch(
        "app.youtube_uploader.httpx.Client",
        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport)),
    ):
        execute_youtube_upload(
            match_id=match.id,
            render_id=render_job.id,
            remote_key=f"renders/{render_job.filename}",
            upload_url="https://upload.example/cancel-me",
            total_size=len(payload),
            db_repo=db_repo,
            storage_provider=storage,
            chunk_size=262_144,
        )

    assert chunks_sent["count"] == 1
    reloaded = Match.model_validate(db_repo.get_match(match.id))
    assert reloaded.renders[0].youtube_upload.status == "cancelled"


def test_s3_octet_stream_content_type_normalized_to_video_mp4(isolated_env):
    """Regression: S3 objects defaulting to binary/octet-stream must still send video/mp4 to YouTube."""
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    payload = b"V" * 1024
    match, render_job = _seed_completed_render(db_repo, storage, content=payload)

    seen_content_types = []

    def fake_s3_stream(remote_name, range_header=None):
        return {
            "body": _FakeS3Body([payload]),
            "content_length": len(payload),
            "content_range": None,
            "content_type": "binary/octet-stream",
            "status_code": 200,
        }

    def fake_transport(request: httpx.Request) -> httpx.Response:
        seen_content_types.append(request.headers.get("Content-Type"))
        return httpx.Response(200, json={"id": "ytS3Ok", "status": {"privacyStatus": "unlisted"}})

    real_client = httpx.Client
    with patch.object(storage, "get_object_stream", side_effect=fake_s3_stream), patch(
        "app.youtube_uploader.httpx.Client",
        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport)),
    ):
        execute_youtube_upload(
            match_id=match.id,
            render_id=render_job.id,
            remote_key=f"renders/{render_job.filename}",
            upload_url="https://upload.example/s3-mime",
            total_size=len(payload),
            db_repo=db_repo,
            storage_provider=storage,
            chunk_size=262_144,
            content_type="binary/octet-stream",
        )

    assert seen_content_types == ["video/mp4"]
    reloaded = Match.model_validate(db_repo.get_match(match.id))
    assert reloaded.renders[0].youtube_upload.status == "completed"
    assert reloaded.renders[0].youtube_upload.video_id == "ytS3Ok"


def test_resumable_upload_handles_partial_308_range_and_5xx_offset_resync(isolated_env):
    """Regression: partial 308 Range commit and 503 offset query re-sync remaining bytes cleanly."""
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    payload = bytes(range(256)) * 2048  # 524,288 bytes (2 x 256 KB)
    match, render_job = _seed_completed_render(db_repo, storage, content=payload)

    committed = bytearray()
    step = {"n": 0}

    def fake_transport(request: httpx.Request) -> httpx.Response:
        step["n"] += 1
        cr = request.headers["Content-Range"]

        # Status probe after transient error: report exact committed offset
        if cr == f"bytes */{len(payload)}":
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(committed) - 1}"})

        range_part = cr.split(" ")[1].split("/")[0]
        start_b, end_b = [int(x) for x in range_part.split("-")]
        assert start_b == len(committed)

        if step["n"] == 1:
            # Partially commit only the first half of chunk 1 (131,072 bytes)
            half = len(request.content) // 2
            committed.extend(request.content[:half])
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(committed) - 1}"})

        if step["n"] == 2:
            # Commit half of the remaining tail then simulate 503 so client queries offset
            half = len(request.content) // 2
            committed.extend(request.content[:half])
            return httpx.Response(503, text="Backend blip")

        # Normal commit for remaining slices
        committed.extend(request.content)
        if len(committed) < len(payload):
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(committed) - 1}"})
        return httpx.Response(200, json={"id": "ytResumed42", "status": {"privacyStatus": "unlisted"}})

    real_client = httpx.Client
    with patch("app.youtube_uploader.time.sleep", return_value=None), patch(
        "app.youtube_uploader.httpx.Client",
        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport)),
    ):
        execute_youtube_upload(
            match_id=match.id,
            render_id=render_job.id,
            remote_key=f"renders/{render_job.filename}",
            upload_url="https://upload.example/resync",
            total_size=len(payload),
            db_repo=db_repo,
            storage_provider=storage,
            chunk_size=262_144,
        )

    assert bytes(committed) == payload
    reloaded = Match.model_validate(db_repo.get_match(match.id))
    assert reloaded.renders[0].youtube_upload.status == "completed"
    assert reloaded.renders[0].youtube_upload.video_id == "ytResumed42"


def test_cancel_does_not_overwrite_completed_youtube_upload(isolated_env):
    """Regression: cancelling after upload already completed must be a safe no-op."""
    client = isolated_env["client"]
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    match, render_job = _seed_completed_render(db_repo, storage)
    render_job.youtube_upload = YouTubeUploadInfo(
        status="completed",
        progress=100,
        stage="Uploaded to YouTube",
        video_id="ytDone123",
        video_url="https://www.youtube.com/watch?v=ytDone123",
        studio_url="https://studio.youtube.com/video/ytDone123/edit",
    )
    db_repo.update_match_fields(match.id, {"renders": [render_job.model_dump()]})

    res = client.post(f"/api/matches/{match.id}/renders/{render_job.id}/youtube/cancel")
    assert res.status_code == 200
    assert res.json()["status"] == "noop"

    reloaded = Match.model_validate(db_repo.get_match(match.id))
    assert reloaded.renders[0].youtube_upload.status == "completed"
    assert reloaded.renders[0].youtube_upload.video_id == "ytDone123"


def test_whitespace_title_rejected_and_reservation_released_on_db_error(isolated_env):
    """Regression: whitespace-only titles return 422; DB write errors release reservation cleanly."""
    client = isolated_env["client"]
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    match, render_job = _seed_completed_render(db_repo, storage, content=b"M" * 512)

    # Whitespace-only title rejected before OAuth/YouTube calls
    res_blank = client.post(
        f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
        json={"title": "    ", "description": "", "privacy_status": "unlisted", "access_token": "tok"},
    )
    assert res_blank.status_code == 422
    assert render_job.id not in ACTIVE_YOUTUBE_UPLOADS

    # If DB status write returns None (render concurrently deleted), return 404 and release reservation
    with patch("app.youtube_uploader.initiate_resumable_upload", return_value="https://upload.example/s"), \
         patch("app.youtube_uploader.update_youtube_upload_status", return_value=None):
        res_gone = client.post(
            f"/api/matches/{match.id}/renders/{render_job.id}/youtube",
            json={"title": "Valid Title", "description": "", "privacy_status": "unlisted", "access_token": "tok"},
        )
        assert res_gone.status_code == 404
        assert render_job.id not in ACTIVE_YOUTUBE_UPLOADS


def test_stalled_308_upload_fails_instead_of_misaligning(isolated_env):
    """Regression: repeated 308 responses with no byte progress must fail instead of advancing chunks."""
    db_repo = isolated_env["db"]
    storage = isolated_env["storage"]
    payload = b"S" * 600_000
    match, render_job = _seed_completed_render(db_repo, storage, content=payload)

    calls = {"count": 0}

    def fake_transport(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        # Always report only byte 0 committed (never advancing past slice_start on subsequent slices)
        return httpx.Response(308, headers={"Range": "bytes=0-0"})

    real_client = httpx.Client
    with patch("app.youtube_uploader.time.sleep", return_value=None), patch(
        "app.youtube_uploader.httpx.Client",
        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(fake_transport)),
    ):
        execute_youtube_upload(
            match_id=match.id,
            render_id=render_job.id,
            remote_key=f"renders/{render_job.filename}",
            upload_url="https://upload.example/stalled",
            total_size=len(payload),
            db_repo=db_repo,
            storage_provider=storage,
            chunk_size=262_144,
        )

    reloaded = Match.model_validate(db_repo.get_match(match.id))
    yt = reloaded.renders[0].youtube_upload
    assert yt is not None
    assert yt.status == "failed"
    assert "stalled" in (yt.error or "").lower()
