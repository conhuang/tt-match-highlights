"""
Stateless multi-user YouTube Data API v3 resumable uploader.

Streams rendered video files directly from storage (S3 or local filesystem)
to YouTube in fixed-size chunks without buffering the entire file on disk or
persisting any user OAuth credentials.
"""

import logging
import os
import threading
import time
from datetime import datetime
from typing import Dict, Iterator, List, Optional, Tuple

import httpx

from app.job_queue import youtube_upload_semaphore
from app.models import Match, YouTubeUploadInfo
from app.render_adapter import renders_update_lock

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
YOUTUBE_RESUMABLE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
# YouTube Sports category ID
YOUTUBE_SPORTS_CATEGORY_ID = "17"
# YouTube requires every non-final chunk to be a multiple of 256 KB (262,144 bytes).
# 8 MB keeps EC2 memory footprint small while giving smooth progress updates.
YOUTUBE_CHUNK_SIZE = 8 * 1024 * 1024
MAX_CHUNK_RETRIES = 3

_cancel_lock = threading.Lock()
CANCELLED_YOUTUBE_UPLOADS = set()
ACTIVE_YOUTUBE_UPLOADS = set()


def try_reserve_youtube_upload(render_id: str) -> bool:
    """Atomically reserves an upload slot for a render_id to prevent duplicate concurrent uploads."""
    with _cancel_lock:
        if render_id in ACTIVE_YOUTUBE_UPLOADS:
            return False
        ACTIVE_YOUTUBE_UPLOADS.add(render_id)
        CANCELLED_YOUTUBE_UPLOADS.discard(render_id)
        return True


def release_youtube_upload_reservation(render_id: str) -> None:
    """Releases an active upload reservation for a render_id."""
    with _cancel_lock:
        ACTIVE_YOUTUBE_UPLOADS.discard(render_id)


class YouTubeUploadError(Exception):
    """Structured error raised for YouTube OAuth or Data API failures."""

    def __init__(self, message: str, status_code: int = 502, reason: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.reason = reason


def _sanitize_tags(tags: Optional[List[str]]) -> List[str]:
    """Sanitizes tags according to YouTube's constraints (no angle brackets, <=500 chars total)."""
    if not tags:
        return ["table tennis", "ping pong", "match highlights"]

    cleaned: List[str] = []
    total_len = 0
    seen = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        tag = raw.replace("<", "").replace(">", "").strip()
        if not tag:
            continue
        lower = tag.lower()
        if lower in seen:
            continue
        # YouTube counts commas/quotes toward the 500-char aggregate tags limit
        added_len = len(tag) + (3 if " " in tag else 1)
        if total_len + added_len > 480:
            break
        cleaned.append(tag)
        seen.add(lower)
        total_len += added_len
    return cleaned


def _parse_youtube_error(response: httpx.Response) -> Tuple[str, Optional[str]]:
    """Extracts a user-friendly error message and API reason code from a YouTube API response."""
    reason = None
    raw_message = None
    try:
        payload = response.json()
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            raw_message = err_obj.get("message")
            errors = err_obj.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                reason = errors[0].get("reason")
        elif isinstance(payload.get("error_description"), str):
            raw_message = payload.get("error_description")
            reason = payload.get("error") if isinstance(payload.get("error"), str) else None
    except Exception:
        pass

    if reason == "quotaExceeded":
        return (
            "Daily YouTube upload quota has been reached for this app. Please try again after midnight Pacific Time.",
            reason,
        )
    if reason == "youtubeSignupRequired":
        return (
            "The selected Google account does not have a YouTube channel yet. Please create a YouTube channel first and try again.",
            reason,
        )
    if reason == "uploadLimitExceeded":
        return (
            "Your YouTube channel has reached its daily upload limit. Please try again later.",
            reason,
        )
    if reason in ("authError", "invalid_grant") or response.status_code == 401:
        return (
            "YouTube authorization expired or was rejected. Please re-authorize and try again.",
            reason or "authError",
        )
    if reason == "forbidden" or response.status_code == 403:
        detail = f" ({raw_message})" if raw_message else ""
        return (
            f"YouTube denied upload permission for this account{detail}. Make sure YouTube Data API v3 is enabled and you granted upload permission.",
            reason or "forbidden",
        )
    if raw_message:
        return (f"YouTube API error: {raw_message}", reason)
    return (f"YouTube API request failed with HTTP {response.status_code}.", reason)


def exchange_google_auth_code(
    auth_code: str,
    redirect_uri: str = "postmessage",
    timeout: float = 15.0,
) -> str:
    """
    Exchanges a one-time Google OAuth authorization code (from GIS initCodeClient)
    for a short-lived access token. Never persists or logs the token or secret.
    """
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip().strip('"').strip("'")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip().strip('"').strip("'")
    if not client_id or not client_secret:
        raise YouTubeUploadError(
            "Server is not configured for Google OAuth code exchange (missing GOOGLE_CLIENT_ID or GOOGLE_CLIENT_SECRET).",
            status_code=500,
            reason="server_misconfigured",
        )

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                GOOGLE_TOKEN_ENDPOINT,
                data={
                    "code": auth_code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
    except httpx.HTTPError as exc:
        logger.warning(f"Failed contacting Google token endpoint: {exc.__class__.__name__}")
        raise YouTubeUploadError(
            "Could not reach Google OAuth servers to verify authorization. Please try again.",
            status_code=502,
            reason="network_error",
        )

    if resp.status_code != 200:
        msg, reason = _parse_youtube_error(resp)
        http_status = 401 if resp.status_code in (400, 401) else 502
        raise YouTubeUploadError(msg, status_code=http_status, reason=reason)

    data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise YouTubeUploadError(
            "Google OAuth did not return an access token. Please re-authorize and try again.",
            status_code=401,
            reason="missing_access_token",
        )
    return access_token


def initiate_resumable_upload(
    access_token: str,
    title: str,
    description: str,
    privacy_status: str,
    total_size: int,
    tags: Optional[List[str]] = None,
    content_type: str = "video/mp4",
    timeout: float = 20.0,
) -> str:
    """
    Initiates a YouTube Data API v3 resumable upload session and returns the
    session upload URI from the `Location` response header.
    """
    if total_size <= 0:
        raise YouTubeUploadError(
            "Rendered video file is empty or missing from storage.",
            status_code=404,
            reason="empty_file",
        )

    metadata = {
        "snippet": {
            "title": title.strip()[:100],
            "description": (description or "").strip()[:5000],
            "categoryId": YOUTUBE_SPORTS_CATEGORY_ID,
            "tags": _sanitize_tags(tags),
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(total_size),
        "X-Upload-Content-Type": normalize_video_content_type(content_type),
    }

    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            resp = client.post(YOUTUBE_RESUMABLE_UPLOAD_URL, headers=headers, json=metadata)
    except httpx.HTTPError as exc:
        logger.warning(f"Failed initiating YouTube resumable upload: {exc.__class__.__name__}")
        raise YouTubeUploadError(
            "Could not reach YouTube upload servers. Please try again.",
            status_code=502,
            reason="network_error",
        )

    if resp.status_code not in (200, 201):
        msg, reason = _parse_youtube_error(resp)
        if resp.status_code == 401:
            http_status = 401
        elif resp.status_code == 403:
            http_status = 429 if reason == "quotaExceeded" else 403
        elif resp.status_code == 400:
            http_status = 400
        else:
            http_status = 502
        raise YouTubeUploadError(msg, status_code=http_status, reason=reason)

    upload_url = resp.headers.get("Location") or resp.headers.get("location")
    if not upload_url:
        raise YouTubeUploadError(
            "YouTube did not return a resumable upload session URL.",
            status_code=502,
            reason="missing_location",
        )
    return upload_url


def _iter_fixed_chunks(stream_data: Dict, chunk_size: int = YOUTUBE_CHUNK_SIZE) -> Iterator[bytes]:
    """
    Reads bytes from either an S3 StreamingBody (`stream_data['body']`) or a
    local file iterator (`stream_data['iter']`) and yields exact `chunk_size`
    chunks (except possibly the final chunk). Always closes S3 streams cleanly.
    """
    body = stream_data.get("body")
    iterator = stream_data.get("iter")
    buffer = bytearray()

    try:
        if body is not None:
            # Botocore StreamingBody supports iter_chunks() or read()
            if hasattr(body, "iter_chunks"):
                source = body.iter_chunks(chunk_size=1024 * 1024)
            else:
                def _read_iter():
                    while True:
                        piece = body.read(1024 * 1024)
                        if not piece:
                            break
                        yield piece
                source = _read_iter()
        elif iterator is not None:
            source = iterator
        else:
            raise ValueError("Storage stream did not provide a readable body or iterator.")

        for piece in source:
            if not piece:
                continue
            buffer.extend(piece)
            while len(buffer) >= chunk_size:
                yield bytes(buffer[:chunk_size])
                del buffer[:chunk_size]

        if buffer:
            yield bytes(buffer)
    finally:
        if body is not None and hasattr(body, "close"):
            try:
                body.close()
            except Exception:
                pass


def update_youtube_upload_status(
    match_id: str,
    render_id: str,
    db_repo,
    **updates,
) -> Optional[YouTubeUploadInfo]:
    """Thread-safely updates `youtube_upload` fields on a specific RenderJob inside a match."""
    with renders_update_lock:
        record = db_repo.get_match(match_id)
        if not record:
            return None

        match = Match.model_validate(record)
        updated_info: Optional[YouTubeUploadInfo] = None
        updated_renders = []

        for r in match.renders:
            if r.id == render_id:
                existing = r.youtube_upload.model_dump() if r.youtube_upload else {}
                existing.update(updates)
                r.youtube_upload = YouTubeUploadInfo.model_validate(existing)
                updated_info = r.youtube_upload
            updated_renders.append(r.model_dump())

        if updated_info is not None:
            db_repo.update_match_fields(match_id, {"renders": updated_renders})
        return updated_info


def is_youtube_upload_cancelled(render_id: str) -> bool:
    with _cancel_lock:
        return render_id in CANCELLED_YOUTUBE_UPLOADS


def clear_youtube_upload_cancelled(render_id: str) -> None:
    with _cancel_lock:
        CANCELLED_YOUTUBE_UPLOADS.discard(render_id)


def normalize_video_content_type(content_type: Optional[str]) -> str:
    """Normalizes generic S3 binary/octet-stream values to a valid video MIME type for YouTube."""
    if not content_type or not isinstance(content_type, str):
        return "video/mp4"
    cleaned = content_type.split(";")[0].strip().lower()
    if cleaned.startswith("video/"):
        return cleaned
    return "video/mp4"


def _parse_range_header(range_header: Optional[str]) -> Optional[int]:
    """
    Parses a YouTube resumable upload `Range: bytes=0-<end>` header and returns
    the next byte offset expected (`end + 1`), or None if absent/unparseable.
    """
    if not range_header or not isinstance(range_header, str):
        return None
    val = range_header.strip()
    if val.lower().startswith("bytes="):
        val = val[6:]
    parts = val.split("-")
    if len(parts) != 2:
        return None
    try:
        end_byte = int(parts[1].strip())
        return end_byte + 1 if end_byte >= 0 else None
    except ValueError:
        return None


def cancel_youtube_upload(match_id: str, render_id: str, db_repo) -> bool:
    """
    Safely cancels an active YouTube upload. Only transitions state and marks
    the render cancelled if the render currently has `youtube_upload.status == 'uploading'`,
    preventing race conditions from overwriting a just-completed upload.
    """
    now_iso = datetime.utcnow().isoformat() + "Z"
    with renders_update_lock:
        record = db_repo.get_match(match_id)
        if not record:
            return False

        match = Match.model_validate(record)
        cancelled = False
        updated_renders = []

        for r in match.renders:
            if r.id == render_id and r.youtube_upload and r.youtube_upload.status == "uploading":
                with _cancel_lock:
                    CANCELLED_YOUTUBE_UPLOADS.add(render_id)
                existing = r.youtube_upload.model_dump()
                existing.update(
                    {
                        "status": "cancelled",
                        "stage": "Cancelled",
                        "error": "Upload cancelled by user.",
                        "completed_at": now_iso,
                    }
                )
                r.youtube_upload = YouTubeUploadInfo.model_validate(existing)
                cancelled = True
            updated_renders.append(r.model_dump())

        if cancelled:
            db_repo.update_match_fields(match_id, {"renders": updated_renders})
        return cancelled


def _query_upload_offset(
    client: httpx.Client,
    upload_url: str,
    total_size: int,
) -> Tuple[Optional[int], Optional[httpx.Response]]:
    """
    Queries YouTube's resumable upload status (`Content-Range: bytes */<total_size>`)
    to re-sync the exact committed byte offset after a transient 5xx or network error.
    Returns `(next_offset, final_or_error_response)`.
    """
    resp = client.put(
        upload_url,
        content=b"",
        headers={
            "Content-Length": "0",
            "Content-Range": f"bytes */{total_size}",
        },
    )
    if resp.status_code in (200, 201):
        return (total_size, resp)
    if resp.status_code == 308:
        next_offset = _parse_range_header(resp.headers.get("Range") or resp.headers.get("range"))
        return (next_offset if next_offset is not None else 0, None)
    return (None, resp)


def _upload_chunk_with_retries(
    client: httpx.Client,
    upload_url: str,
    chunk: bytes,
    start_byte: int,
    total_size: int,
    content_type: str = "video/mp4",
    render_id: Optional[str] = None,
) -> Tuple[httpx.Response, int]:
    """
    Uploads a single byte-range chunk with exponential backoff on transient 5xx/network errors.
    Handles partial commits reported by YouTube's `308` `Range` header and re-syncs upload
    offset via `Content-Range: bytes */<total_size>` before retrying after transient failures.
    Returns `(response, committed_end_exclusive)`.
    """
    chunk_end_exclusive = start_byte + len(chunk)
    rel_offset = 0
    last_exc: Optional[Exception] = None
    last_resp: Optional[httpx.Response] = None
    retries_used = 0

    while rel_offset < len(chunk):
        if render_id and is_youtube_upload_cancelled(render_id):
            return (httpx.Response(499), start_byte + rel_offset)

        slice_bytes = chunk[rel_offset:]
        slice_start = start_byte + rel_offset
        slice_end = chunk_end_exclusive - 1
        headers = {
            "Content-Length": str(len(slice_bytes)),
            "Content-Range": f"bytes {slice_start}-{slice_end}/{total_size}",
            "Content-Type": content_type,
        }

        try:
            resp = client.put(upload_url, content=slice_bytes, headers=headers)
            last_resp = resp

            if resp.status_code in (200, 201):
                return (resp, chunk_end_exclusive)

            if resp.status_code == 308:
                committed = _parse_range_header(resp.headers.get("Range") or resp.headers.get("range"))
                if committed is None or committed >= chunk_end_exclusive:
                    return (resp, chunk_end_exclusive)
                if committed > slice_start:
                    # Partial chunk committed; advance and send remaining bytes
                    rel_offset = committed - start_byte
                    continue
                # No forward progress on 308; fall through to bounded retry
                retries_used += 1
                if retries_used >= MAX_CHUNK_RETRIES:
                    raise YouTubeUploadError(
                        "YouTube upload stalled without acknowledging chunk bytes. Please try again.",
                        status_code=502,
                        reason="stalled_upload",
                    )
                time.sleep(2 ** (retries_used - 1))
                continue

            if resp.status_code >= 500 and retries_used < MAX_CHUNK_RETRIES - 1:
                retries_used += 1
                time.sleep(2 ** (retries_used - 1))
                try:
                    synced_offset, status_resp = _query_upload_offset(client, upload_url, total_size)
                    if status_resp is not None:
                        return (status_resp, chunk_end_exclusive if status_resp.status_code in (200, 201) else slice_start)
                    if synced_offset is not None:
                        if synced_offset >= chunk_end_exclusive:
                            return (httpx.Response(308, headers={"Range": f"bytes=0-{synced_offset - 1}"}), synced_offset)
                        if synced_offset >= start_byte:
                            rel_offset = synced_offset - start_byte
                except httpx.HTTPError:
                    pass
                continue

            return (resp, slice_start)

        except httpx.HTTPError as exc:
            last_exc = exc
            if retries_used < MAX_CHUNK_RETRIES - 1:
                retries_used += 1
                time.sleep(2 ** (retries_used - 1))
                try:
                    synced_offset, status_resp = _query_upload_offset(client, upload_url, total_size)
                    if status_resp is not None:
                        return (status_resp, chunk_end_exclusive if status_resp.status_code in (200, 201) else slice_start)
                    if synced_offset is not None:
                        if synced_offset >= chunk_end_exclusive:
                            return (httpx.Response(308, headers={"Range": f"bytes=0-{synced_offset - 1}"}), synced_offset)
                        if synced_offset >= start_byte:
                            rel_offset = synced_offset - start_byte
                except httpx.HTTPError:
                    pass
                continue
            raise YouTubeUploadError(
                f"Network error while uploading video chunk to YouTube: {exc.__class__.__name__}",
                status_code=502,
                reason="network_error",
            ) from exc

    if last_resp is not None:
        return (last_resp, chunk_end_exclusive)
    err_name = last_exc.__class__.__name__ if last_exc is not None else "UnknownError"
    raise YouTubeUploadError(
        f"Failed to upload chunk to YouTube: {err_name}",
        status_code=502,
        reason="network_error",
    )


def execute_youtube_upload(
    match_id: str,
    render_id: str,
    remote_key: str,
    upload_url: str,
    total_size: int,
    db_repo,
    storage_provider,
    chunk_size: int = YOUTUBE_CHUNK_SIZE,
    content_type: str = "video/mp4",
) -> None:
    """
    Background worker that streams a rendered video directly from storage to an
    already-initiated YouTube resumable upload URL and updates progress in the DB.
    """
    total_mb = total_size / (1024 * 1024)
    normalized_content_type = normalize_video_content_type(content_type)
    acquired = False
    try:
        if is_youtube_upload_cancelled(render_id):
            return

        if not youtube_upload_semaphore.acquire(blocking=False):
            update_youtube_upload_status(
                match_id,
                render_id,
                db_repo,
                status="uploading",
                progress=0,
                stage="Waiting for upload slot...",
                error=None,
            )
            while not acquired:
                if is_youtube_upload_cancelled(render_id):
                    return
                acquired = youtube_upload_semaphore.acquire(timeout=0.5)
        else:
            acquired = True

        if is_youtube_upload_cancelled(render_id):
            return

        update_youtube_upload_status(
            match_id,
            render_id,
            db_repo,
            status="uploading",
            progress=1,
            stage=f"Streaming to YouTube (0.0 / {total_mb:.1f} MB)",
            error=None,
        )

        stream_data = storage_provider.get_object_stream(remote_key)
        if not stream_data:
            raise YouTubeUploadError(
                "Rendered video file could not be opened from storage.",
                status_code=404,
                reason="file_missing",
            )

        offset = 0
        final_response: Optional[httpx.Response] = None

        with httpx.Client(timeout=httpx.Timeout(120.0, connect=20.0), follow_redirects=False) as client:
            for chunk in _iter_fixed_chunks(stream_data, chunk_size=chunk_size):
                if is_youtube_upload_cancelled(render_id):
                    logger.info(f"YouTube upload cancelled for render {render_id}")
                    return

                resp, new_offset = _upload_chunk_with_retries(
                    client=client,
                    upload_url=upload_url,
                    chunk=chunk,
                    start_byte=offset,
                    total_size=total_size,
                    content_type=normalized_content_type,
                    render_id=render_id,
                )

                if is_youtube_upload_cancelled(render_id):
                    logger.info(f"YouTube upload cancelled for render {render_id}")
                    return

                if resp.status_code in (200, 201):
                    final_response = resp
                    offset = new_offset
                    break
                elif resp.status_code == 308:
                    offset = new_offset
                    pct = min(99, max(1, int((offset / total_size) * 100)))
                    sent_mb = offset / (1024 * 1024)
                    update_youtube_upload_status(
                        match_id,
                        render_id,
                        db_repo,
                        status="uploading",
                        progress=pct,
                        stage=f"Uploading to YouTube ({sent_mb:.1f} / {total_mb:.1f} MB)",
                    )
                else:
                    msg, reason = _parse_youtube_error(resp)
                    raise YouTubeUploadError(msg, status_code=resp.status_code, reason=reason)

        if final_response is None:
            raise YouTubeUploadError(
                "Stream ended before YouTube finalized the upload.",
                status_code=502,
                reason="incomplete_upload",
            )

        video_payload = final_response.json()
        video_id = video_payload.get("id")
        if not video_id:
            raise YouTubeUploadError(
                "YouTube completed the upload but did not return a video ID.",
                status_code=502,
                reason="missing_video_id",
            )

        actual_privacy = (
            video_payload.get("status", {}).get("privacyStatus")
            if isinstance(video_payload.get("status"), dict)
            else None
        )
        completed_at = datetime.utcnow().isoformat() + "Z"
        updates = {
            "status": "completed",
            "progress": 100,
            "stage": "Uploaded to YouTube",
            "video_id": video_id,
            "video_url": f"https://www.youtube.com/watch?v={video_id}",
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "error": None,
            "completed_at": completed_at,
        }
        if actual_privacy:
            updates["privacy_status"] = actual_privacy

        update_youtube_upload_status(match_id, render_id, db_repo, **updates)
        logger.info(f"YouTube upload completed for match={match_id} render={render_id} video_id={video_id}")

    except YouTubeUploadError as exc:
        logger.warning(f"YouTube upload failed for match={match_id} render={render_id}: {exc.message}")
        if not is_youtube_upload_cancelled(render_id):
            update_youtube_upload_status(
                match_id,
                render_id,
                db_repo,
                status="failed",
                stage="Upload failed",
                error=exc.message,
                completed_at=datetime.utcnow().isoformat() + "Z",
            )
    except Exception as exc:
        logger.error(f"Unexpected YouTube upload error for match={match_id} render={render_id}: {exc}", exc_info=True)
        if not is_youtube_upload_cancelled(render_id):
            update_youtube_upload_status(
                match_id,
                render_id,
                db_repo,
                status="failed",
                stage="Upload failed",
                error="Unexpected error while streaming video to YouTube. Please try again.",
                completed_at=datetime.utcnow().isoformat() + "Z",
            )
    finally:
        clear_youtube_upload_cancelled(render_id)
        release_youtube_upload_reservation(render_id)
        if acquired:
            youtube_upload_semaphore.release()
