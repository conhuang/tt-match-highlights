import React, { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { Match, MatchEvent, RenderJob, RenderOptions, SaveStatus } from '../types';
import { WorkspaceHeader } from './WorkspaceHeader';
import { VideoSection } from './VideoSection';
import { StatusPanel } from './StatusPanel';
import { SidebarLogs } from './SidebarLogs';
import { RenderHistory } from './RenderHistory';
import { MatchStatsView } from './MatchStatsView';
import { Card, Badge, Button } from './ui';
import { AlertTriangle, RotateCcw, Trash2 } from 'lucide-react';
import { useKeyboardShortcuts } from '../hooks/useKeyboardShortcuts';
import {
    fetchMatch,
    saveMatchEvents,
    updateMatch,
    createRenderJob,
    fetchMatchRenders,
    deleteRenderJob,
    cancelRenderJob,
    cancelYouTubeUpload
} from '../services/api';
import { RenderOptionsForm } from './RenderOptionsForm';
import { FirstServerCard } from './FirstServerCard';
import { YouTubeUploadModal } from './YouTubeUploadModal';

const AUTOSAVE_DEBOUNCE_MS = 400;
const VIDEO_RECOVERY_COOLDOWN_MS = 15000;
const MAX_VIDEO_RECOVERY_ATTEMPTS = 2;
const POST_PROCESSING_POLL_INTERVAL_MS = 5000;
const UNSAVED_EVENTS_PREFIX = 'tt_unsaved_events_';

interface UnsavedEventsBackup {
    matchId: string;
    events: MatchEvent[];
    updatedAt: number;
}

function getUnsavedEventsKey(matchId: string): string {
    return `${UNSAVED_EVENTS_PREFIX}${matchId}`;
}

function readUnsavedEventsBackup(matchId: string): { events: MatchEvent[]; updatedAt: number } | null {
    try {
        const raw = localStorage.getItem(getUnsavedEventsKey(matchId));
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (!parsed || !Array.isArray(parsed.events) || typeof parsed.updatedAt !== 'number') {
            return null;
        }
        return { events: parsed.events, updatedAt: parsed.updatedAt };
    } catch {
        return null;
    }
}

function writeUnsavedEventsBackup(matchId: string, events: MatchEvent[]): void {
    try {
        localStorage.setItem(
            getUnsavedEventsKey(matchId),
            JSON.stringify({ events, updatedAt: Date.now() })
        );
    } catch {
        // Ignore storage quota or privacy mode errors
    }
}

function clearUnsavedEventsBackup(matchId: string): void {
    try {
        localStorage.removeItem(getUnsavedEventsKey(matchId));
    } catch {
        // Ignore storage errors
    }
}

function normalizeEventsForComparison(events: MatchEvent[]) {
    return events.map(e => ({
        start: e.start,
        end: e.end,
        winner: e.winner ?? null,
        timeout_player: e.timeout_player ?? null,
        isHighlight: Boolean(e.isHighlight),
        game: e.game ?? null
    }));
}

function eventsAreEqual(a: MatchEvent[], b: MatchEvent[]): boolean {
    return JSON.stringify(normalizeEventsForComparison(a)) === JSON.stringify(normalizeEventsForComparison(b));
}

interface WorkspaceViewProps {
    currentMatch: Match;
    onBack: () => void;
    onMatchUpdated: (updater: Match | ((prev: Match) => Match), targetMatchId?: string) => void;
    onLogout?: () => void;
}

function mergeMatchPreservingUrls(prev: Match, partial: Match): Match {
    return {
        ...prev,
        ...partial,
        video_url: partial.video_url || prev.video_url,
        preview_video_url: partial.preview_video_url || prev.preview_video_url,
        preview_resolutions: partial.preview_resolutions || prev.preview_resolutions,
        rendered_video_url: partial.rendered_video_url || prev.rendered_video_url,
        renders: partial.renders?.length && partial.renders.some(r => r.video_url)
            ? partial.renders
            : prev.renders
    };
}

export const WorkspaceView: React.FC<WorkspaceViewProps> = ({
    currentMatch,
    onBack,
    onMatchUpdated,
    onLogout
}) => {
    const videoRef = useRef<HTMLVideoElement>(null);
    const [pendingStartTime, setPendingStartTime] = useState<number | null>(null);
    const [isRenderingJob, setIsRenderingJob] = useState<boolean>(false);
    const [youtubeModalRender, setYoutubeModalRender] = useState<RenderJob | null>(null);

    // Derive primitive URL strings so useMemo only recomputes when an actual URL string changes
    const url480 = currentMatch.preview_resolutions?.['480p'] || `/api/matches/${currentMatch.id}/preview?res=480p`;
    const url720 = currentMatch.preview_resolutions?.['720p'] || currentMatch.preview_video_url || `/api/matches/${currentMatch.id}/preview?res=720p`;
    const urlOrig = currentMatch.preview_resolutions?.['original'] || currentMatch.video_url || `/api/matches/${currentMatch.id}/stream`;

    const availableResolutions = useMemo(() => [
        { id: '480p', label: '480p', url: url480 },
        { id: '720p', label: '720p', url: url720 },
        { id: 'original', label: 'Original', url: urlOrig }
    ], [url480, url720, urlOrig]);

    const resolutionUrlMapRef = useRef<Record<string, string>>({
        '480p': url480,
        '720p': url720,
        original: urlOrig
    });
    resolutionUrlMapRef.current = {
        '480p': url480,
        '720p': url720,
        original: urlOrig
    };

    const [selectedResolution, setSelectedResolution] = useState<string>(() => {
        return localStorage.getItem('tt_preferred_resolution') || '720p';
    });
    const [pendingSeekTime, setPendingSeekTime] = useState<number | null>(null);
    const [wasPlaying, setWasPlaying] = useState<boolean>(false);

    const resolveUrlForResolution = useCallback((resId: string) => {
        return resolutionUrlMapRef.current[resId] || resolutionUrlMapRef.current['720p'] || resolutionUrlMapRef.current.original;
    }, []);

    const [activeVideoSrc, setActiveVideoSrc] = useState<string>(() => resolveUrlForResolution(selectedResolution));
    const [activePreviewUrl, setActivePreviewUrl] = useState<string | null>(null);
    const [activePreviewRenderId, setActivePreviewRenderId] = useState<string | null>(null);

    // Keep activeVideoSrc strictly keyed on semantic identity (match.id, video_filename, selectedResolution, activePreviewUrl)
    // so event autosaves or render status updates never reload or seek-reset the video element.
    useEffect(() => {
        if (activePreviewUrl) {
            setActiveVideoSrc(activePreviewUrl);
        } else {
            setActiveVideoSrc(resolveUrlForResolution(selectedResolution));
        }
    }, [currentMatch.id, currentMatch.video_filename, selectedResolution, activePreviewUrl, resolveUrlForResolution]);

    // Track expired pre-signed URL recovery attempts to prevent infinite retry loops
    const videoRecoveryRef = useRef<{ attempts: number; lastAttemptAt: number; inFlight: boolean }>({
        attempts: 0,
        lastAttemptAt: 0,
        inFlight: false
    });

    const handleVideoCanPlay = useCallback(() => {
        videoRecoveryRef.current.attempts = 0;
    }, []);

    const mergeRefreshedVideoFields = useCallback((prev: Match, refreshed: Match): Match => {
        if (prev.id !== refreshed.id) return prev;
        return {
            ...prev,
            video_url: refreshed.video_url ?? prev.video_url,
            preview_video_url: refreshed.preview_video_url ?? prev.preview_video_url,
            preview_video_filename: refreshed.preview_video_filename ?? prev.preview_video_filename,
            preview_video_480p_filename: refreshed.preview_video_480p_filename ?? prev.preview_video_480p_filename,
            preview_resolutions: refreshed.preview_resolutions ?? prev.preview_resolutions,
            rendered_video_url: refreshed.rendered_video_url ?? prev.rendered_video_url,
            renders: prev.renders?.map(r => {
                const updatedRender = refreshed.renders?.find(rr => rr.id === r.id);
                return updatedRender?.video_url ? { ...r, video_url: updatedRender.video_url } : r;
            }) || refreshed.renders || []
        };
    }, []);

    const handleVideoError = useCallback(async (e: React.SyntheticEvent<HTMLVideoElement>): Promise<boolean> => {
        const video = e.currentTarget;
        const now = Date.now();
        const tracker = videoRecoveryRef.current;

        if (tracker.inFlight) return false;
        if (tracker.attempts >= MAX_VIDEO_RECOVERY_ATTEMPTS && (now - tracker.lastAttemptAt) < VIDEO_RECOVERY_COOLDOWN_MS) {
            return false;
        }
        if ((now - tracker.lastAttemptAt) >= VIDEO_RECOVERY_COOLDOWN_MS) {
            tracker.attempts = 0;
        }

        tracker.inFlight = true;
        tracker.attempts += 1;
        tracker.lastAttemptAt = now;

        const targetMatchId = currentMatch.id;
        const resumeTime = !isNaN(video.currentTime) ? video.currentTime : 0;
        const shouldResume = !video.paused;

        try {
            const refreshed = await fetchMatch(targetMatchId, { refreshUrls: true });

            // Merge only refreshed URL/preview fields for the matching match ID so newer local event edits are preserved
            onMatchUpdated(prev => mergeRefreshedVideoFields(prev, refreshed), targetMatchId);

            if (matchIdRef.current !== targetMatchId) {
                return false;
            }

            let nextSrc: string | undefined;
            if (activePreviewUrl) {
                const matchedRender = activePreviewRenderId
                    ? refreshed.renders?.find(r => r.id === activePreviewRenderId)
                    : undefined;
                nextSrc = matchedRender?.video_url || undefined;
                if (nextSrc && nextSrc !== activePreviewUrl) {
                    setPendingSeekTime(resumeTime);
                    setWasPlaying(shouldResume);
                    setActivePreviewUrl(nextSrc);
                    setActiveVideoSrc(nextSrc);
                    return true;
                }
            } else {
                const refreshedMap: Record<string, string> = {
                    '480p': refreshed.preview_resolutions?.['480p'] || `/api/matches/${targetMatchId}/preview?res=480p`,
                    '720p': refreshed.preview_resolutions?.['720p'] || refreshed.preview_video_url || `/api/matches/${targetMatchId}/preview?res=720p`,
                    original: refreshed.preview_resolutions?.['original'] || refreshed.video_url || `/api/matches/${targetMatchId}/stream`
                };
                resolutionUrlMapRef.current = refreshedMap;
                nextSrc = refreshedMap[selectedResolution] || refreshedMap['720p'] || refreshedMap.original;
                if (nextSrc && nextSrc !== activeVideoSrc) {
                    setPendingSeekTime(resumeTime);
                    setWasPlaying(shouldResume);
                    setActiveVideoSrc(nextSrc);
                    return true;
                }
            }
            return false;
        } catch (err) {
            console.error('Failed to refresh expired video URL:', err);
            return false;
        } finally {
            tracker.inFlight = false;
        }
    }, [currentMatch.id, activePreviewUrl, activePreviewRenderId, selectedResolution, activeVideoSrc, onMatchUpdated, mergeRefreshedVideoFields]);

    const handleSelectResolution = (resId: string) => {
        if (resId === selectedResolution) return;
        if (videoRef.current) {
            setPendingSeekTime(videoRef.current.currentTime);
            setWasPlaying(!videoRef.current.paused);
        }
        setSelectedResolution(resId);
        localStorage.setItem('tt_preferred_resolution', resId);
    };

    const handleRetryVideo = useCallback(async () => {
        const targetMatchId = currentMatch.id;
        let resolvedSrc = activeVideoSrc;
        try {
            const refreshed = await fetchMatch(targetMatchId, { refreshUrls: true });
            onMatchUpdated(prev => mergeRefreshedVideoFields(prev, refreshed), targetMatchId);
            if (matchIdRef.current !== targetMatchId) {
                return;
            }
            if (activePreviewUrl) {
                const matchedRender = activePreviewRenderId
                    ? refreshed.renders?.find(r => r.id === activePreviewRenderId)
                    : undefined;
                resolvedSrc = matchedRender?.video_url || activePreviewUrl;
                if (resolvedSrc !== activePreviewUrl) {
                    setActivePreviewUrl(resolvedSrc);
                    setActiveVideoSrc(resolvedSrc);
                    return;
                }
            } else {
                const refreshedMap: Record<string, string> = {
                    '480p': refreshed.preview_resolutions?.['480p'] || `/api/matches/${targetMatchId}/preview?res=480p`,
                    '720p': refreshed.preview_resolutions?.['720p'] || refreshed.preview_video_url || `/api/matches/${targetMatchId}/preview?res=720p`,
                    original: refreshed.preview_resolutions?.['original'] || refreshed.video_url || `/api/matches/${targetMatchId}/stream`
                };
                resolutionUrlMapRef.current = refreshedMap;
                resolvedSrc = refreshedMap[selectedResolution] || refreshedMap['720p'] || refreshedMap.original;
                if (resolvedSrc !== activeVideoSrc) {
                    setActiveVideoSrc(resolvedSrc);
                    return;
                }
            }
        } catch (err) {
            console.error('Failed to refresh match for video retry:', err);
        }

        // URL did not change; suppress immediate duplicate auto-recovery fetch on error and reload manually
        videoRecoveryRef.current.attempts = MAX_VIDEO_RECOVERY_ATTEMPTS;
        videoRecoveryRef.current.lastAttemptAt = Date.now();
        if (videoRef.current) {
            videoRef.current.load();
        }
    }, [currentMatch.id, activeVideoSrc, onMatchUpdated, mergeRefreshedVideoFields, activePreviewUrl, activePreviewRenderId, selectedResolution]);

    // Polling for active render jobs and YouTube uploads — keyed strictly on match ID + boolean active flag
    const hasActiveRenderOrUpload = Boolean(
        currentMatch.renders?.some(
            r =>
                r.status === 'rendering' ||
                r.status === 'pending' ||
                r.status === 'queued' ||
                r.youtube_upload?.status === 'uploading'
        )
    );
    useEffect(() => {
        if (!hasActiveRenderOrUpload) return;

        const targetMatchId = currentMatch.id;
        const interval = setInterval(async () => {
            try {
                const renders = await fetchMatchRenders(targetMatchId);
                onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
                    ...prev,
                    renders
                }), targetMatchId);
            } catch (err) {
                console.error('Render polling error:', err);
            }
        }, 2500);

        return () => clearInterval(interval);
    }, [currentMatch.id, hasActiveRenderOrUpload, onMatchUpdated]);

    // Poll match metadata (without refreshing S3 video URLs) while FastStart/previews are running
    const isPostProcessing =
        currentMatch.post_processing_status === 'queued' ||
        currentMatch.post_processing_status === 'processing';

    useEffect(() => {
        if (!isPostProcessing) return;

        const targetMatchId = currentMatch.id;
        let cancelled = false;
        const interval = setInterval(async () => {
            try {
                const refreshed = await fetchMatch(targetMatchId, { refreshUrls: false });
                if (cancelled) return;
                onMatchUpdated(prev => {
                    if (prev.id !== targetMatchId) return prev;
                    return {
                        ...prev,
                        post_processing_status: refreshed.post_processing_status ?? null,
                        post_processing_stage: refreshed.post_processing_stage ?? null,
                        preview_video_filename: refreshed.preview_video_filename ?? prev.preview_video_filename,
                        preview_video_480p_filename: refreshed.preview_video_480p_filename ?? prev.preview_video_480p_filename,
                        fps: refreshed.fps ?? prev.fps,
                        duration: refreshed.duration ?? prev.duration,
                        width: refreshed.width ?? prev.width,
                        height: refreshed.height ?? prev.height
                    };
                }, targetMatchId);
            } catch (err) {
                console.error('Post-processing polling error:', err);
            }
        }, POST_PROCESSING_POLL_INTERVAL_MS);

        return () => {
            cancelled = true;
            clearInterval(interval);
        };
    }, [currentMatch.id, isPostProcessing, onMatchUpdated]);

    // Debounced, sequenced autosave with in-flight flush tracking, per-match isolation & localStorage backup
    const [saveStatus, setSaveStatus] = useState<SaveStatus>('idle');
    const [unsavedBackup, setUnsavedBackup] = useState<UnsavedEventsBackup | null>(null);
    const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const savedResetTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const saveSeqByMatchRef = useRef<Record<string, number>>({});
    const pendingSaveRef = useRef<{ matchId: string; events: MatchEvent[]; seq: number } | null>(null);
    const activeSaveControllerRef = useRef<AbortController | null>(null);
    const inFlightSavePromiseRef = useRef<Promise<void> | null>(null);
    const inFlightSaveMatchIdRef = useRef<string | null>(null);
    const matchIdRef = useRef<string>(currentMatch.id);
    matchIdRef.current = currentMatch.id;
    const currentEventsRef = useRef<MatchEvent[]>(currentMatch.events);
    currentEventsRef.current = currentMatch.events;

    // On match load/switch, check if an unsaved localStorage backup exists that differs from server events
    useEffect(() => {
        const targetMatchId = currentMatch.id;
        const backup = readUnsavedEventsBackup(targetMatchId);
        if (!backup) {
            setUnsavedBackup(null);
            return;
        }
        if (eventsAreEqual(backup.events, currentEventsRef.current)) {
            clearUnsavedEventsBackup(targetMatchId);
            setUnsavedBackup(null);
            return;
        }
        setUnsavedBackup({
            matchId: targetMatchId,
            events: backup.events,
            updatedAt: backup.updatedAt
        });
    }, [currentMatch.id]);

    const persistEventsNow = useCallback((
        targetMatchId: string,
        eventsToSave: MatchEvent[],
        reqSeq: number,
        options?: { keepalive?: boolean }
    ): Promise<void> => {
        // Only abort an in-flight save if it targets the same match (never abort a prior match's flush)
        if (activeSaveControllerRef.current && inFlightSaveMatchIdRef.current === targetMatchId) {
            activeSaveControllerRef.current.abort();
        }
        const controller = options?.keepalive ? null : new AbortController();
        activeSaveControllerRef.current = controller;

        if (targetMatchId === matchIdRef.current) {
            setSaveStatus('saving');
        }

        let savePromise!: Promise<void>;
        savePromise = (async () => {
            try {
                const result = await saveMatchEvents(targetMatchId, eventsToSave, {
                    signal: controller?.signal,
                    keepalive: options?.keepalive,
                    onRetry: () => {
                        if (
                            targetMatchId === matchIdRef.current &&
                            reqSeq === (saveSeqByMatchRef.current[targetMatchId] || 0)
                        ) {
                            setSaveStatus('retrying');
                        }
                    }
                });
                // Ignore stale out-of-order responses if newer local edits happened for this match
                if (reqSeq !== (saveSeqByMatchRef.current[targetMatchId] || 0)) {
                    return;
                }
                clearUnsavedEventsBackup(targetMatchId);
                setUnsavedBackup(prev => (prev?.matchId === targetMatchId ? null : prev));
                onMatchUpdated(
                    prev => (prev.id !== result.id ? prev : mergeMatchPreservingUrls(prev, result)),
                    targetMatchId
                );
                if (targetMatchId === matchIdRef.current) {
                    setSaveStatus('saved');
                    if (savedResetTimerRef.current) {
                        clearTimeout(savedResetTimerRef.current);
                    }
                    savedResetTimerRef.current = setTimeout(() => {
                        if (
                            targetMatchId === matchIdRef.current &&
                            reqSeq === (saveSeqByMatchRef.current[targetMatchId] || 0)
                        ) {
                            setSaveStatus('idle');
                        }
                    }, 2000);
                }
            } catch (err: any) {
                if (err?.name === 'AbortError' || reqSeq !== (saveSeqByMatchRef.current[targetMatchId] || 0)) {
                    return;
                }
                console.error('Save failed:', err);
                if (targetMatchId === matchIdRef.current) {
                    setSaveStatus('failed');
                }
            } finally {
                if (activeSaveControllerRef.current === controller) {
                    activeSaveControllerRef.current = null;
                }
                if (inFlightSavePromiseRef.current === savePromise) {
                    inFlightSavePromiseRef.current = null;
                    inFlightSaveMatchIdRef.current = null;
                }
            }
        })();

        inFlightSavePromiseRef.current = savePromise;
        inFlightSaveMatchIdRef.current = targetMatchId;
        return savePromise;
    }, [onMatchUpdated]);

    const flushPendingSave = useCallback(async (options?: { keepalive?: boolean; matchId?: string }) => {
        const pending = pendingSaveRef.current;
        if (pending && (!options?.matchId || pending.matchId === options.matchId)) {
            if (saveTimerRef.current) {
                clearTimeout(saveTimerRef.current);
                saveTimerRef.current = null;
            }
            pendingSaveRef.current = null;
            await persistEventsNow(pending.matchId, pending.events, pending.seq, options);
            return;
        }

        // Wait for any already in-flight PATCH for this match to settle before dependent writes proceed
        const inFlight = inFlightSavePromiseRef.current;
        if (inFlight && (!options?.matchId || inFlightSaveMatchIdRef.current === options.matchId)) {
            await inFlight;
        }
    }, [persistEventsNow]);

    // Flush any pending save against the previous match ID when navigating directly between matches
    const prevMatchIdRef = useRef<string>(currentMatch.id);
    useEffect(() => {
        if (prevMatchIdRef.current !== currentMatch.id) {
            const previousMatchId = prevMatchIdRef.current;
            prevMatchIdRef.current = currentMatch.id;
            if (pendingSaveRef.current?.matchId === previousMatchId) {
                void flushPendingSave({ keepalive: true, matchId: previousMatchId });
            }
            setActivePreviewUrl(null);
            setActivePreviewRenderId(null);
            setPendingStartTime(null);
            setSaveStatus('idle');
            setYoutubeModalRender(null);
        }
    }, [currentMatch.id, flushPendingSave]);

    const autoSave = useCallback((updatedEvents: MatchEvent[], immediate: boolean = false) => {
        const targetMatchId = currentMatch.id;
        writeUnsavedEventsBackup(targetMatchId, updatedEvents);
        setUnsavedBackup(prev => (prev?.matchId === targetMatchId ? null : prev));

        onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
            ...prev,
            events: updatedEvents
        }), targetMatchId);

        const reqSeq = (saveSeqByMatchRef.current[targetMatchId] || 0) + 1;
        saveSeqByMatchRef.current[targetMatchId] = reqSeq;
        pendingSaveRef.current = { matchId: targetMatchId, events: updatedEvents, seq: reqSeq };

        if (saveTimerRef.current) {
            clearTimeout(saveTimerRef.current);
            saveTimerRef.current = null;
        }

        if (immediate) {
            pendingSaveRef.current = null;
            void persistEventsNow(targetMatchId, updatedEvents, reqSeq);
            return;
        }

        setSaveStatus('saving');
        saveTimerRef.current = setTimeout(() => {
            saveTimerRef.current = null;
            const latest = pendingSaveRef.current;
            pendingSaveRef.current = null;
            if (latest) {
                void persistEventsNow(latest.matchId, latest.events, latest.seq);
            }
        }, AUTOSAVE_DEBOUNCE_MS);
    }, [currentMatch.id, onMatchUpdated, persistEventsNow]);

    const handleRetrySave = useCallback(() => {
        const eventsToSave = pendingSaveRef.current?.matchId === currentMatch.id
            ? pendingSaveRef.current.events
            : currentMatch.events;
        autoSave(eventsToSave, true);
    }, [currentMatch.id, currentMatch.events, autoSave]);

    const handleRestoreBackup = useCallback(() => {
        if (!unsavedBackup || unsavedBackup.matchId !== currentMatch.id) return;
        const eventsToRestore = unsavedBackup.events;
        setUnsavedBackup(null);
        autoSave(eventsToRestore, true);
    }, [unsavedBackup, currentMatch.id, autoSave]);

    const handleDiscardBackup = useCallback(() => {
        clearUnsavedEventsBackup(currentMatch.id);
        setUnsavedBackup(null);
    }, [currentMatch.id]);

    // Flush any debounced events if the tab closes or WorkspaceView unmounts
    useEffect(() => {
        const handleBeforeUnload = () => {
            void flushPendingSave({ keepalive: true });
        };
        window.addEventListener('beforeunload', handleBeforeUnload);
        return () => {
            window.removeEventListener('beforeunload', handleBeforeUnload);
            if (savedResetTimerRef.current) {
                clearTimeout(savedResetTimerRef.current);
            }
            if (pendingSaveRef.current) {
                void flushPendingSave({ keepalive: true });
            } else if (saveTimerRef.current) {
                clearTimeout(saveTimerRef.current);
            }
        };
    }, [flushPendingSave]);

    const handleAddEvent = useCallback((newEvent: MatchEvent) => {
        const newEvents = [...currentMatch.events, newEvent];
        autoSave(newEvents);
    }, [currentMatch.events, autoSave]);

    const handleUndoEvent = useCallback(() => {
        if (currentMatch.events.length === 0) return;
        const newEvents = [...currentMatch.events];
        newEvents.pop();
        autoSave(newEvents);
    }, [currentMatch.events, autoSave]);

    const handleToggleHighlightLastEvent = useCallback(() => {
        if (currentMatch.events.length === 0) return;
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        const lastIndex = sorted.length - 1;
        sorted[lastIndex] = { ...sorted[lastIndex], isHighlight: !sorted[lastIndex].isHighlight };
        autoSave(sorted);
    }, [currentMatch.events, autoSave]);

    const handleSetTimeoutLastEvent = useCallback((player: 'player1' | 'player2') => {
        if (currentMatch.events.length === 0) return;
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        const lastIndex = sorted.length - 1;
        const targetPlayer = player === 'player1' ? currentMatch.player1 : currentMatch.player2;
        const newTimeout = sorted[lastIndex].timeout_player === targetPlayer ? null : targetPlayer;
        sorted[lastIndex] = { ...sorted[lastIndex], timeout_player: newTimeout };
        autoSave(sorted);
    }, [currentMatch.events, currentMatch.player1, currentMatch.player2, autoSave]);

    // Attach shortcuts hook
    useKeyboardShortcuts({
        isActive: !youtubeModalRender,
        currentMatch,
        videoRef,
        pendingStartTime,
        setPendingStartTime,
        activeGame: 1,
        onAddEvent: handleAddEvent,
        onUndoEvent: handleUndoEvent,
        onToggleHighlightLastEvent: handleToggleHighlightLastEvent,
        onSetTimeoutLastEvent: handleSetTimeoutLastEvent
    });

    const handleSeek = (time: number) => {
        if (videoRef.current && videoRef.current.src) {
            const currentRate = videoRef.current.playbackRate;
            videoRef.current.currentTime = time;
            videoRef.current.playbackRate = currentRate;
            videoRef.current.play().catch(() => {});
        }
    };

    const handleToggleHighlight = (index: number, isHighlight: boolean) => {
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        if (sorted[index]) {
            sorted[index] = { ...sorted[index], isHighlight };
            autoSave(sorted);
        }
    };

    const handleUpdateTimeout = (index: number, timeoutPlayer: string | null) => {
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        if (sorted[index]) {
            sorted[index] = { ...sorted[index], timeout_player: timeoutPlayer };
            autoSave(sorted);
        }
    };

    const handleUpdateWinner = (index: number, newWinner: string | null) => {
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        if (sorted[index]) {
            sorted[index] = { ...sorted[index], winner: newWinner };
            autoSave(sorted);
        }
    };

    const handleUpdateEventTimestamp = (index: number, newStart: number, newEnd: number) => {
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        if (sorted[index]) {
            sorted[index] = {
                ...sorted[index],
                start: newStart,
                end: newEnd
            };
            sorted.sort((a, b) => a.start - b.start || a.end - b.end);
            autoSave(sorted);
        }
    };

    const handleDeleteEvent = (index: number) => {
        const sorted = [...currentMatch.events].sort((a, b) => a.start - b.start || a.end - b.end);
        const updated = sorted.filter((_, i) => i !== index);
        autoSave(updated);
    };

    const handleCreateRender = async (
        type: 'full_match' | 'highlights',
        label: string,
        options: RenderOptions
    ) => {
        const targetMatchId = currentMatch.id;
        setIsRenderingJob(true);
        try {
            // Ensure any debounced or in-flight event edits are persisted before rendering starts
            await flushPendingSave({ matchId: targetMatchId });
            const newJob = await createRenderJob(targetMatchId, type, label, options);
            onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
                ...prev,
                renders: [...(prev.renders || []), newJob]
            }), targetMatchId);
        } catch (err: any) {
            alert(err.message || 'Failed to start render job.');
        } finally {
            setIsRenderingJob(false);
        }
    };

    const handleDeleteRender = async (renderId: string) => {
        if (!window.confirm('Are you sure you want to delete this rendered video?')) return;
        const targetMatchId = currentMatch.id;
        try {
            await deleteRenderJob(targetMatchId, renderId);
            const deleted = currentMatch.renders?.find(r => r.id === renderId);
            onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
                ...prev,
                renders: (prev.renders || []).filter(r => r.id !== renderId)
            }), targetMatchId);
            if (activePreviewUrl && ((deleted && deleted.video_url === activePreviewUrl) || activePreviewRenderId === renderId)) {
                setActivePreviewUrl(null);
                setActivePreviewRenderId(null);
            }
        } catch (err: any) {
            alert(err.message || 'Failed to delete render job.');
        }
    };

    const handleCancelRender = async (renderId: string) => {
        const targetMatchId = currentMatch.id;
        try {
            await cancelRenderJob(targetMatchId, renderId);
            const renders = await fetchMatchRenders(targetMatchId);
            onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
                ...prev,
                renders
            }), targetMatchId);
        } catch (err: any) {
            alert(err.message || 'Failed to cancel render job.');
        }
    };

    const handleCancelYouTubeUpload = async (renderId: string) => {
        const targetMatchId = currentMatch.id;
        try {
            await cancelYouTubeUpload(targetMatchId, renderId);
            const renders = await fetchMatchRenders(targetMatchId);
            onMatchUpdated(prev => (prev.id !== targetMatchId ? prev : {
                ...prev,
                renders
            }), targetMatchId);
        } catch (err: any) {
            alert(err.message || 'Failed to cancel YouTube upload.');
        }
    };

    const handleYouTubeUploadStarted = useCallback((updatedJob: RenderJob) => {
        const targetMatchId = currentMatch.id;
        onMatchUpdated(prev => {
            if (prev.id !== targetMatchId) return prev;
            const existing = prev.renders || [];
            const nextRenders = existing.map(r => (r.id === updatedJob.id ? { ...r, ...updatedJob } : r));
            return { ...prev, renders: nextRenders };
        }, targetMatchId);
    }, [currentMatch.id, onMatchUpdated]);

    const handlePreviewRender = (videoUrl: string) => {
        const matched = currentMatch.renders?.find(r => r.video_url === videoUrl);
        setActivePreviewRenderId(matched?.id || null);
        setActivePreviewUrl(videoUrl);
    };

    const handleResetToOriginalVideo = () => {
        setActivePreviewUrl(null);
        setActivePreviewRenderId(null);
    };

    const handleBackClick = async () => {
        await flushPendingSave({ matchId: currentMatch.id });
        if (videoRef.current) {
            videoRef.current.pause();
            videoRef.current.src = '';
        }
        onBack();
    };

    const handleSaveMetadata = async (updates: { name?: string; player1?: string; player2?: string; first_server?: 'player1' | 'player2' }) => {
        const targetMatchId = currentMatch.id;
        await flushPendingSave({ matchId: targetMatchId });
        const updated = await updateMatch(targetMatchId, updates);
        onMatchUpdated(prev => (prev.id !== updated.id ? prev : mergeMatchPreservingUrls(prev, updated)), targetMatchId);
    };

    return (
        <div className="workspace-view">
            <WorkspaceHeader
                currentMatch={currentMatch}
                onBack={handleBackClick}
                onSaveMetadata={handleSaveMetadata}
                onLogout={onLogout}
            />

            {unsavedBackup && unsavedBackup.matchId === currentMatch.id && (
                <Card variant="resume" className="unsaved-backup-card" role="alert">
                    <div className="unsaved-backup-content">
                        <div className="unsaved-backup-info">
                            <Badge variant="warning" icon={<AlertTriangle size={12} />}>
                                Unsaved Local Backup
                            </Badge>
                            <span className="unsaved-backup-text">
                                Found {unsavedBackup.events.length} locally saved point{unsavedBackup.events.length === 1 ? '' : 's'} from{' '}
                                {new Date(unsavedBackup.updatedAt).toLocaleString(undefined, {
                                    month: 'short',
                                    day: 'numeric',
                                    hour: 'numeric',
                                    minute: '2-digit'
                                })}{' '}
                                that differ from the server copy.
                            </span>
                        </div>
                        <div className="unsaved-backup-actions">
                            <Button
                                variant="primary"
                                size="sm"
                                icon={<RotateCcw size={13} />}
                                onClick={handleRestoreBackup}
                            >
                                Restore & Save
                            </Button>
                            <Button
                                variant="secondary"
                                size="sm"
                                icon={<Trash2 size={13} />}
                                onClick={handleDiscardBackup}
                            >
                                Discard Backup
                            </Button>
                        </div>
                    </div>
                </Card>
            )}

            <div className="workspace-grid">
                <div className="workspace-left">
                    <VideoSection
                        ref={videoRef}
                        src={activeVideoSrc}
                        match={currentMatch}
                        activePreviewUrl={activePreviewUrl}
                        selectedResolution={selectedResolution}
                        onSelectResolution={handleSelectResolution}
                        availableResolutions={availableResolutions}
                        pendingSeekTime={pendingSeekTime}
                        wasPlaying={wasPlaying}
                        onSeekRestored={() => setPendingSeekTime(null)}
                        onRetryVideo={handleRetryVideo}
                        onVideoError={handleVideoError}
                        onVideoCanPlay={handleVideoCanPlay}
                    />
                    <StatusPanel
                        pendingStartTime={pendingStartTime}
                        player1={currentMatch.player1}
                        player2={currentMatch.player2}
                    />
                    <RenderHistory
                        renders={currentMatch.renders || []}
                        onPreviewRender={handlePreviewRender}
                        onDeleteRender={handleDeleteRender}
                        onCancelRender={handleCancelRender}
                        onOpenYouTubeUpload={(render) => setYoutubeModalRender(render)}
                        onCancelYouTubeUpload={handleCancelYouTubeUpload}
                        activePreviewUrl={activePreviewUrl}
                        onResetToOriginalVideo={handleResetToOriginalVideo}
                    />
                    <MatchStatsView
                        match={currentMatch}
                        onJumpToTime={handleSeek}
                    />
                </div>
                <div className="workspace-right">
                    <FirstServerCard
                        currentMatch={currentMatch}
                        onFirstServerChange={async (fs: 'player1' | 'player2') => {
                            const targetMatchId = currentMatch.id;
                            try {
                                await flushPendingSave({ matchId: targetMatchId });
                                const updated = await updateMatch(targetMatchId, { first_server: fs });
                                onMatchUpdated(
                                    prev => (prev.id !== updated.id ? prev : mergeMatchPreservingUrls(prev, updated)),
                                    targetMatchId
                                );
                            } catch (err) {
                                console.error('Failed to update first server:', err);
                            }
                        }}
                    />
                    <SidebarLogs
                        currentMatch={currentMatch}
                        onSeek={handleSeek}
                        onToggleHighlight={handleToggleHighlight}
                        onUpdateTimeout={handleUpdateTimeout}
                        onUpdateEventTimestamp={handleUpdateEventTimestamp}
                        onUpdateWinner={handleUpdateWinner}
                        onDeleteEvent={handleDeleteEvent}
                        onSaveEvents={() => autoSave(currentMatch.events, true)}
                        onRetrySave={handleRetrySave}
                        saveStatus={saveStatus}
                        getCurrentVideoTime={() => videoRef.current?.currentTime || 0}
                    />
                    <RenderOptionsForm
                        onSubmit={handleCreateRender}
                        hasHighlights={currentMatch.events.some(e => e.isHighlight)}
                        isRendering={isRenderingJob}
                        player1={currentMatch.player1}
                        player2={currentMatch.player2}
                    />
                </div>
            </div>

            <YouTubeUploadModal
                isOpen={Boolean(youtubeModalRender)}
                match={currentMatch}
                renderJob={youtubeModalRender}
                onClose={() => setYoutubeModalRender(null)}
                onUploadStarted={handleYouTubeUploadStarted}
            />
        </div>
    );
};
