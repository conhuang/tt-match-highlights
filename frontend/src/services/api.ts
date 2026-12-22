import {
    AuthConfig,
    Match,
    MatchEvent,
    CreateMatchInput,
    InitializeResponse,
    UploadPart,
    ResumeSession,
    RenderJob,
    RenderOptions,
    YouTubePrivacyStatus
} from '../types';

const CHUNK_SIZE = 50 * 1024 * 1024; // 50MB
const CONCURRENCY_LIMIT = 3;
const UPLOAD_URL_REFRESH_AGE_MS = 45 * 60 * 1000; // 45 minutes
const MAX_CHUNK_RETRIES = 3;
const DEFAULT_RETRY_STATUSES = [429, 502, 503, 504];

export interface RetryOptions {
    maxRetries?: number;
    baseDelayMs?: number;
    maxDelayMs?: number;
    retryStatuses?: number[];
    onRetry?: (attempt: number, maxRetries: number, delayMs: number) => void;
}

interface HttpError extends Error {
    status?: number;
}

function createHttpError(message: string, status: number): HttpError {
    const err = new Error(message) as HttpError;
    err.status = status;
    return err;
}

function computeBackoffDelay(attempt: number, baseDelayMs: number, maxDelayMs: number): number {
    const expDelay = baseDelayMs * Math.pow(2, attempt - 1);
    const jitter = 0.75 + Math.random() * 0.5;
    return Math.min(maxDelayMs, Math.round(expDelay * jitter));
}

function sleepWithAbort(delayMs: number, signal?: AbortSignal | null): Promise<void> {
    if (!signal) {
        return new Promise(resolve => setTimeout(resolve, delayMs));
    }
    if (signal.aborted) {
        return Promise.reject(new DOMException('The operation was aborted.', 'AbortError'));
    }
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
            signal.removeEventListener('abort', onAbort);
            resolve();
        }, delayMs);
        const onAbort = () => {
            clearTimeout(timer);
            reject(new DOMException('The operation was aborted.', 'AbortError'));
        };
        signal.addEventListener('abort', onAbort, { once: true });
    });
}

function isAbortError(err: unknown, signal?: AbortSignal | null): boolean {
    if (signal?.aborted) return true;
    return err instanceof DOMException
        ? err.name === 'AbortError'
        : Boolean(err && typeof err === 'object' && (err as { name?: string }).name === 'AbortError');
}

export async function fetchWithRetry(
    input: RequestInfo | URL,
    init?: RequestInit,
    options?: RetryOptions
): Promise<Response> {
    const maxRetries = options?.maxRetries ?? 5;
    const baseDelayMs = options?.baseDelayMs ?? 500;
    const maxDelayMs = options?.maxDelayMs ?? 6000;
    const retryStatuses = new Set(options?.retryStatuses ?? DEFAULT_RETRY_STATUSES);

    let lastError: unknown;
    for (let attempt = 0; attempt <= maxRetries; attempt++) {
        try {
            const response = await fetch(input, init);
            if (!retryStatuses.has(response.status) || attempt === maxRetries) {
                return response;
            }
            const nextAttempt = attempt + 1;
            const retryAfterHeader = response.headers.get('Retry-After');
            const parsedRetryAfter = retryAfterHeader ? Number(retryAfterHeader) : NaN;
            const delayMs = Number.isFinite(parsedRetryAfter) && parsedRetryAfter > 0
                ? Math.min(maxDelayMs, Math.round(parsedRetryAfter * 1000))
                : computeBackoffDelay(nextAttempt, baseDelayMs, maxDelayMs);

            options?.onRetry?.(nextAttempt, maxRetries, delayMs);
            await sleepWithAbort(delayMs, init?.signal);
        } catch (err) {
            if (isAbortError(err, init?.signal)) {
                throw err;
            }
            lastError = err;
            if (attempt === maxRetries) {
                throw err;
            }
            const nextAttempt = attempt + 1;
            const delayMs = computeBackoffDelay(nextAttempt, baseDelayMs, maxDelayMs);
            options?.onRetry?.(nextAttempt, maxRetries, delayMs);
            await sleepWithAbort(delayMs, init?.signal);
        }
    }

    throw lastError instanceof Error ? lastError : new Error('Request failed after retries.');
}

export function getAuthHeaders(): Record<string, string> {
    const token = sessionStorage.getItem('beta_id_token') || localStorage.getItem('beta_id_token');
    if (!token) return {};
    return {
        'Authorization': `Bearer ${token}`,
        'X-Beta-Auth-Token': token
    };
}

export async function verifyAuthToken(token: string): Promise<any> {
    const response = await fetch('/api/auth/verify', {
        headers: {
            'Authorization': `Bearer ${token}`,
            'X-Beta-Auth-Token': token
        }
    });
    if (!response.ok) {
        const errData = await response.json().catch(() => ({}));
        throw createHttpError(errData.detail || 'Authentication failed or email not whitelisted.', response.status);
    }
    return response.json();
}

interface ApiError extends Error {
    status?: number;
}

async function buildApiError(response: Response, fallbackMessage: string): Promise<ApiError> {
    const errData = await response.json().catch(() => ({}));
    const err: ApiError = new Error(errData?.detail || fallbackMessage);
    err.status = response.status;
    return err;
}

export async function fetchMatches(): Promise<Match[]> {
    const response = await fetchWithRetry('/api/matches', {
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw await buildApiError(response, 'Failed to fetch matches.');
    }
    return response.json();
}

export async function fetchMatch(matchId: string, options?: { refreshUrls?: boolean }): Promise<Match> {
    const query = options?.refreshUrls ? '?refresh_urls=true' : '';
    const response = await fetchWithRetry(`/api/matches/${matchId}${query}`, {
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw await buildApiError(response, 'Failed to load match details.');
    }
    return response.json();
}

export async function createMatch(input: CreateMatchInput): Promise<Match> {
    const response = await fetchWithRetry(
        '/api/matches',
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
            body: JSON.stringify(input)
        },
        { retryStatuses: [502, 503, 504] }
    );
    if (!response.ok) {
        throw createHttpError('Failed to create match metadata.', response.status);
    }
    return response.json();
}

export async function deleteMatch(matchId: string): Promise<void> {
    const response = await fetch(`/api/matches/${matchId}`, {
        method: 'DELETE',
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw createHttpError('Failed to delete match.', response.status);
    }
}

export async function saveMatchEvents(
    matchId: string,
    events: MatchEvent[],
    options?: {
        signal?: AbortSignal;
        keepalive?: boolean;
        onRetry?: (attempt: number, maxRetries: number, delayMs: number) => void;
    }
): Promise<Match> {
    const response = await fetchWithRetry(
        `/api/matches/${matchId}?include_urls=false`,
        {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
            body: JSON.stringify({ events }),
            signal: options?.signal,
            keepalive: options?.keepalive
        },
        { onRetry: options?.onRetry }
    );
    if (!response.ok) {
        throw createHttpError('Failed to save match events.', response.status);
    }
    return response.json();
}

export async function updateMatch(
    matchId: string,
    updates: Partial<Match>,
    options?: {
        includeUrls?: boolean;
        signal?: AbortSignal;
        onRetry?: (attempt: number, maxRetries: number, delayMs: number) => void;
    }
): Promise<Match> {
    const includeUrls = options?.includeUrls ? 'true' : 'false';
    const response = await fetchWithRetry(
        `/api/matches/${matchId}?include_urls=${includeUrls}`,
        {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
            body: JSON.stringify(updates),
            signal: options?.signal
        },
        { onRetry: options?.onRetry }
    );
    if (!response.ok) {
        throw createHttpError('Failed to update match.', response.status);
    }
    return response.json();
}

export async function fetchUploadedParts(
    matchId: string,
    uploadId: string,
    originalFilename: string
): Promise<{ PartNumber: number; ETag: string }[]> {
    const response = await fetchWithRetry(
        `/api/matches/${matchId}/upload/parts?upload_id=${encodeURIComponent(uploadId)}&original_filename=${encodeURIComponent(originalFilename)}`,
        {
            headers: { ...getAuthHeaders() }
        }
    );
    if (!response.ok) {
        let detail = '';
        try {
            const errData = await response.json();
            if (errData?.detail) detail = ` ${errData.detail}`;
        } catch {
            // Ignore JSON parse error
        }
        throw createHttpError(
            `Failed to verify already-uploaded chunks on server (HTTP ${response.status}).${detail} Please retry so completed chunks are not re-uploaded.`,
            response.status
        );
    }
    const data = await response.json();
    return data.parts || [];
}

export async function refreshUploadPartUrls(
    matchId: string,
    uploadId: string,
    originalFilename: string,
    fileSize: number,
    partNumbers?: number[]
): Promise<{ upload_id: string; parts: UploadPart[] }> {
    const body: {
        upload_id: string;
        original_filename: string;
        file_size: number;
        part_numbers?: number[];
    } = {
        upload_id: uploadId,
        original_filename: originalFilename,
        file_size: fileSize
    };
    if (partNumbers && partNumbers.length > 0) {
        body.part_numbers = partNumbers;
    }

    const response = await fetchWithRetry(`/api/matches/${matchId}/upload/refresh-urls`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify(body)
    });

    if (!response.ok) {
        let detail = 'Failed to refresh upload part URLs.';
        try {
            const errData = await response.json();
            if (errData?.detail) detail = errData.detail;
        } catch {
            // Ignore JSON parse error
        }
        throw createHttpError(detail, response.status);
    }

    return response.json();
}

export async function abortUpload(matchId: string, uploadId: string, originalFilename: string): Promise<void> {
    try {
        await fetch(`/api/matches/${matchId}/upload/abort?upload_id=${encodeURIComponent(uploadId)}&original_filename=${encodeURIComponent(originalFilename)}`, {
            method: 'POST',
            headers: { ...getAuthHeaders() }
        });
    } catch {
        // Ignored
    }
    clearResumeSession(matchId);
}

// LocalStorage Persistence Helpers
function readResumeSessionForMatch(matchId: string): ResumeSession | null {
    try {
        const item = localStorage.getItem(`s3_upload_${matchId}`);
        if (item) {
            return JSON.parse(item);
        }
    } catch {
        // Ignore parse error
    }
    return null;
}

export function getStoredResumeSession(): ResumeSession | null {
    for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        if (key && key.startsWith('s3_upload_')) {
            try {
                const item = localStorage.getItem(key);
                if (item) {
                    return JSON.parse(item);
                }
            } catch {
                // Ignore parse error
            }
        }
    }
    return null;
}

export function saveResumeSession(session: ResumeSession): void {
    const normalized: ResumeSession = {
        ...session,
        createdAt: session.createdAt ?? Date.now()
    };
    localStorage.setItem(`s3_upload_${session.matchId}`, JSON.stringify(normalized));
}

export function clearResumeSession(matchId: string): void {
    localStorage.removeItem(`s3_upload_${matchId}`);
}

function persistRefreshedParts(
    matchId: string,
    uploadId: string,
    partsMap: Map<number, UploadPart>,
    refreshedPartNumbers: Set<number>
): void {
    const existing = readResumeSessionForMatch(matchId);
    if (!existing || existing.uploadId !== uploadId) return;
    const mergedParts = Array.from(partsMap.values()).sort((a, b) => a.PartNumber - b.PartNumber);
    const allPartsRefreshed =
        existing.parts.length > 0 &&
        existing.parts.every(p => refreshedPartNumbers.has(p.PartNumber));

    if (allPartsRefreshed) {
        saveResumeSession({
            ...existing,
            parts: mergedParts,
            createdAt: Date.now()
        });
        return;
    }

    const updated: ResumeSession = {
        ...existing,
        parts: mergedParts
    };
    localStorage.setItem(`s3_upload_${matchId}`, JSON.stringify(updated));
}

function isRetryableChunkStatus(status: number): boolean {
    return status === 408 || status === 429 || status >= 500;
}

export async function runUploadQueue(
    matchId: string,
    file: File,
    uploadId: string,
    parts: UploadPart[],
    originalFilename: string,
    onProgress: (percent: number, uploadedMB: number, totalMB: number, statusText: string) => void
): Promise<void> {
    const totalMB = Math.round(file.size / (1024 * 1024));
    onProgress(0, 0, totalMB, 'Checking uploaded parts on server...');

    const uploadedParts = await fetchUploadedParts(matchId, uploadId, originalFilename);
    const uploadedPartNumbers = new Set<number>(uploadedParts.map(p => p.PartNumber));

    const completedPartsMap = new Map<number, string>();
    for (const p of uploadedParts) {
        completedPartsMap.set(p.PartNumber, p.ETag);
    }

    const partsMap = new Map<number, UploadPart>();
    for (const p of parts) {
        partsMap.set(p.PartNumber, { ...p });
    }

    const partProgress: { [key: number]: number } = {};

    // Populate partProgress for already uploaded parts
    for (const p of parts) {
        if (uploadedPartNumbers.has(p.PartNumber)) {
            const start = (p.PartNumber - 1) * CHUNK_SIZE;
            const end = Math.min(start + CHUNK_SIZE, file.size);
            partProgress[p.PartNumber] = end - start;
        }
    }

    const remainingParts = parts
        .filter(p => !uploadedPartNumbers.has(p.PartNumber))
        .map(p => partsMap.get(p.PartNumber)!);

    const getProgressTotals = () => {
        let totalUploaded = 0;
        for (const p in partProgress) {
            totalUploaded += partProgress[p];
        }
        const percent = Math.min((totalUploaded / file.size) * 100, 99.9);
        const uploadedMB = Math.round(totalUploaded / (1024 * 1024));
        return { percent, uploadedMB };
    };

    let statusOverride: string | null = null;
    const emitStatus = (text: string) => {
        statusOverride = text;
        const { percent, uploadedMB } = getProgressTotals();
        onProgress(percent, uploadedMB, totalMB, text);
    };

    const updateProgress = () => {
        const { percent, uploadedMB } = getProgressTotals();
        onProgress(percent, uploadedMB, totalMB, statusOverride ?? `Uploading: ${percent.toFixed(1)}%`);
    };

    updateProgress();

    if (remainingParts.length === 0) {
        onProgress(100, totalMB, totalMB, 'Finalizing video assembly...');
        const completedParts = Array.from(completedPartsMap.entries())
            .sort(([a], [b]) => a - b)
            .map(([PartNumber, ETag]) => ({ PartNumber, ETag }));
        await finalizeUpload(matchId, uploadId, completedParts, originalFilename, (text) => {
            onProgress(100, totalMB, totalMB, text);
        });
        return;
    }

    // Proactively refresh pre-signed URLs on resume if missing createdAt or older than 45 minutes
    const existingSession = readResumeSessionForMatch(matchId);
    const urlAgeMs = existingSession?.createdAt ? Date.now() - existingSession.createdAt : Infinity;
    if (!existingSession?.createdAt || urlAgeMs > UPLOAD_URL_REFRESH_AGE_MS) {
        emitStatus('Refreshing upload URLs...');
        try {
            const refreshed = await refreshUploadPartUrls(
                matchId,
                uploadId,
                originalFilename,
                file.size
            );
            const refreshedPartNumbers = new Set<number>();
            for (const refreshedPart of refreshed.parts) {
                refreshedPartNumbers.add(refreshedPart.PartNumber);
                partsMap.set(refreshedPart.PartNumber, { ...refreshedPart });
                const target = remainingParts.find(p => p.PartNumber === refreshedPart.PartNumber);
                if (target) {
                    target.UploadUrl = refreshedPart.UploadUrl;
                }
            }
            persistRefreshedParts(matchId, uploadId, partsMap, refreshedPartNumbers);
        } catch (err) {
            const status = (err as HttpError)?.status;
            if (status === 401 || status === 403 || status === 404) {
                throw err;
            }
            console.warn('Proactive upload URL refresh failed; proceeding with existing URLs:', err);
        }
        statusOverride = null;
        updateProgress();
    }

    let uploadAborted = false;

    const putChunkOnce = (part: UploadPart): Promise<{ ok: true } | { ok: false; status: number; error: Error; retryable: boolean }> => {
        return new Promise((resolve) => {
            const start = (part.PartNumber - 1) * CHUNK_SIZE;
            const end = Math.min(start + CHUNK_SIZE, file.size);
            const blob = file.slice(start, end);

            const xhr = new XMLHttpRequest();
            xhr.open('PUT', part.UploadUrl);

            xhr.upload.addEventListener('progress', (e: ProgressEvent) => {
                if (e.lengthComputable && !uploadAborted) {
                    partProgress[part.PartNumber] = e.loaded;
                    updateProgress();
                }
            });

            xhr.onload = () => {
                if (xhr.status >= 200 && xhr.status < 300) {
                    let etag = xhr.getResponseHeader('ETag');
                    if (!etag && xhr.responseText) {
                        try {
                            const res = JSON.parse(xhr.responseText);
                            etag = res.ETag;
                        } catch {
                            // Ignore json error
                        }
                    }

                    if (etag) {
                        if (!uploadAborted) {
                            completedPartsMap.set(part.PartNumber, etag);
                            partProgress[part.PartNumber] = end - start;
                            statusOverride = null;
                            updateProgress();
                        }
                        resolve({ ok: true });
                    } else {
                        resolve({
                            ok: false,
                            status: xhr.status,
                            error: new Error(`No ETag header returned for Part #${part.PartNumber}`),
                            retryable: false
                        });
                    }
                } else {
                    resolve({
                        ok: false,
                        status: xhr.status,
                        error: createHttpError(`Failed to upload Part #${part.PartNumber}. Status: ${xhr.status}`, xhr.status),
                        retryable: isRetryableChunkStatus(xhr.status)
                    });
                }
            };

            xhr.onerror = () => resolve({
                ok: false,
                status: 0,
                error: new Error(`Network error during Part #${part.PartNumber}`),
                retryable: true
            });
            xhr.send(blob);
        });
    };

    const uploadChunk = async (part: UploadPart): Promise<void> => {
        let refreshedUrlOnce = false;
        let transientAttempts = 0;

        while (!uploadAborted) {
            const result = await putChunkOnce(part);
            if (result.ok) {
                return;
            }

            if (result.status === 403 && !refreshedUrlOnce) {
                refreshedUrlOnce = true;
                partProgress[part.PartNumber] = 0;
                emitStatus(`Refreshing expired URL for chunk #${part.PartNumber}...`);
                const refreshed = await refreshUploadPartUrls(
                    matchId,
                    uploadId,
                    originalFilename,
                    file.size,
                    [part.PartNumber]
                );
                const updatedPart = refreshed.parts.find(p => p.PartNumber === part.PartNumber);
                if (!updatedPart) {
                    throw new Error(`Server did not return a refreshed URL for Part #${part.PartNumber}.`);
                }
                part.UploadUrl = updatedPart.UploadUrl;
                partsMap.set(part.PartNumber, { ...updatedPart });
                persistRefreshedParts(matchId, uploadId, partsMap, new Set([updatedPart.PartNumber]));
                statusOverride = null;
                continue;
            }

            if (!result.retryable || transientAttempts >= MAX_CHUNK_RETRIES - 1) {
                throw result.error;
            }

            transientAttempts += 1;
            partProgress[part.PartNumber] = 0;
            const delayMs = computeBackoffDelay(transientAttempts, 500, 6000);
            emitStatus(`Retrying chunk #${part.PartNumber} (attempt ${transientAttempts + 1}/${MAX_CHUNK_RETRIES})...`);
            await sleepWithAbort(delayMs);
            if (uploadAborted) {
                return;
            }
            statusOverride = null;
        }
    };

    const queue = [...remainingParts];
    const workers: Promise<void>[] = [];

    const startWorker = async (): Promise<void> => {
        while (queue.length > 0 && !uploadAborted) {
            const part = queue.shift();
            if (part) {
                try {
                    await uploadChunk(part);
                } catch (err) {
                    uploadAborted = true;
                    throw err;
                }
            }
        }
    };

    for (let i = 0; i < Math.min(CONCURRENCY_LIMIT, remainingParts.length); i++) {
        workers.push(startWorker());
    }

    try {
        await Promise.all(workers);
    } catch (err) {
        const { percent, uploadedMB } = getProgressTotals();
        onProgress(percent, uploadedMB, totalMB, 'Upload paused. Your progress is saved — select the same file to resume.');
        throw err;
    }

    const completedParts = Array.from(completedPartsMap.entries())
        .sort(([a], [b]) => a - b)
        .map(([PartNumber, ETag]) => ({ PartNumber, ETag }));

    onProgress(99.9, totalMB, totalMB, 'Finalizing video assembly...');
    await finalizeUpload(matchId, uploadId, completedParts, originalFilename, (text) => {
        onProgress(99.9, totalMB, totalMB, text);
    });
}

async function finalizeUpload(
    matchId: string,
    uploadId: string,
    completedParts: { PartNumber: number; ETag: string }[],
    originalFilename: string,
    onStatusUpdate?: (statusText: string) => void
): Promise<void> {
    const completeResponse = await fetchWithRetry(
        `/api/matches/${matchId}/upload/complete`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
            body: JSON.stringify({
                upload_id: uploadId,
                parts: completedParts,
                original_filename: originalFilename
            })
        },
        {
            onRetry: (attempt, maxRetries) => {
                onStatusUpdate?.(`Server restarting — retrying finalization (${attempt}/${maxRetries})...`);
            }
        }
    );

    if (!completeResponse.ok) {
        let errorMsg = 'Failed to assemble the video on server.';
        try {
            const errData = await completeResponse.json();
            if (errData && errData.detail) errorMsg = errData.detail;
        } catch {
            // Ignore
        }
        throw createHttpError(errorMsg, completeResponse.status);
    }

    // Consume idempotent or standard 200 OK completion payload cleanly
    await completeResponse.json().catch(() => null);
    clearResumeSession(matchId);
}

export async function uploadVideoMultipart(
    matchId: string,
    file: File,
    matchName: string,
    player1: string,
    player2: string,
    onProgress: (percent: number, uploadedMB: number, totalMB: number, statusText: string) => void
): Promise<void> {
    onProgress(0, 0, Math.round(file.size / (1024 * 1024)), 'Initializing upload...');

    const initResponse = await fetchWithRetry(`/api/matches/${matchId}/upload/initialize`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify({
            filename: file.name,
            file_size: file.size
        })
    });

    if (!initResponse.ok) {
        throw createHttpError('Failed to initialize multipart upload.', initResponse.status);
    }

    const { upload_id, parts, original_filename }: InitializeResponse = await initResponse.json();

    const session: ResumeSession = {
        matchId,
        uploadId: upload_id,
        originalFilename: original_filename,
        fileSize: file.size,
        matchName,
        player1,
        player2,
        parts,
        createdAt: Date.now()
    };

    saveResumeSession(session);

    await runUploadQueue(matchId, file, upload_id, parts, original_filename, onProgress);
}

export async function createRenderJob(
    matchId: string,
    type: 'full_match' | 'highlights',
    label?: string,
    options?: Partial<RenderOptions>
): Promise<RenderJob> {
    const response = await fetch(`/api/matches/${matchId}/renders`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify({
            type,
            label,
            options: {
                highlights_only: type === 'highlights',
                include_scoreboard: true,
                include_game_cards: true,
                cpu_mode: true,
                ...options
            }
        })
    });
    if (!response.ok) {
        let errText = 'Failed to initiate video rendering.';
        try {
            const errData = await response.json();
            if (errData && errData.detail) errText = errData.detail;
        } catch {
            // Ignore
        }
        throw createHttpError(errText, response.status);
    }
    return response.json();
}

export async function fetchMatchRenders(matchId: string): Promise<RenderJob[]> {
    const response = await fetchWithRetry(`/api/matches/${matchId}/renders`, {
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw createHttpError('Failed to fetch render jobs.', response.status);
    }
    return response.json();
}

export async function fetchRenderStatus(matchId: string, renderId: string): Promise<RenderJob> {
    const response = await fetchWithRetry(`/api/matches/${matchId}/renders/${renderId}/status`, {
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw createHttpError('Failed to fetch render status.', response.status);
    }
    return response.json();
}

export async function deleteRenderJob(matchId: string, renderId: string): Promise<void> {
    const response = await fetch(`/api/matches/${matchId}/renders/${renderId}`, {
        method: 'DELETE',
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw new Error('Failed to delete render job.');
    }
}

export async function cancelRenderJob(matchId: string, renderId: string): Promise<void> {
    const response = await fetch(`/api/matches/${matchId}/renders/${renderId}/cancel`, {
        method: 'POST',
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw new Error('Failed to cancel render job.');
    }
}

export async function fetchAuthConfig(): Promise<AuthConfig> {
    const response = await fetch('/api/auth/config');
    if (!response.ok) {
        throw await buildApiError(response, 'Failed to load authentication configuration.');
    }
    return response.json();
}

export interface StartYouTubeUploadInput {
    title: string;
    description: string;
    privacy_status: YouTubePrivacyStatus;
    tags?: string[];
    auth_code?: string;
    access_token?: string;
}

export async function startYouTubeUpload(
    matchId: string,
    renderId: string,
    payload: StartYouTubeUploadInput
): Promise<RenderJob> {
    const response = await fetch(`/api/matches/${matchId}/renders/${renderId}/youtube`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body: JSON.stringify(payload)
    });
    if (!response.ok) {
        throw await buildApiError(response, 'Failed to start YouTube upload.');
    }
    return response.json();
}

export async function cancelYouTubeUpload(matchId: string, renderId: string): Promise<void> {
    const response = await fetch(`/api/matches/${matchId}/renders/${renderId}/youtube/cancel`, {
        method: 'POST',
        headers: { ...getAuthHeaders() }
    });
    if (!response.ok) {
        throw await buildApiError(response, 'Failed to cancel YouTube upload.');
    }
}
