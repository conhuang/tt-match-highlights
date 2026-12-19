import React, { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { Match, MatchEvent, RenderOptions } from '../types';
import { WorkspaceHeader } from './WorkspaceHeader';
import { VideoSection } from './VideoSection';
import { StatusPanel } from './StatusPanel';
import { SidebarLogs } from './SidebarLogs';
import { RenderHistory } from './RenderHistory';
import { MatchStatsView } from './MatchStatsView';
import { useKeyboardShortcuts } from '../hooks/useKeyboardShortcuts';
import {
    fetchMatch,
    saveMatchEvents,
    updateMatch,
    createRenderJob,
    fetchMatchRenders,
    deleteRenderJob,
    cancelRenderJob
} from '../services/api';
import { RenderOptionsForm } from './RenderOptionsForm';
import { FirstServerCard } from './FirstServerCard';

const AUTOSAVE_DEBOUNCE_MS = 400;
const VIDEO_RECOVERY_COOLDOWN_MS = 15000;
const MAX_VIDEO_RECOVERY_ATTEMPTS = 2;

interface WorkspaceViewProps {
    currentMatch: Match;
    onBack: () => void;
    onMatchUpdated: (updater: Match | ((prev: Match) => Match)) => void;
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

    // Reset render preview state if switching to a different match
    const prevMatchIdRef = useRef<string>(currentMatch.id);
    useEffect(() => {
        if (prevMatchIdRef.current !== currentMatch.id) {
            prevMatchIdRef.current = currentMatch.id;
            setActivePreviewUrl(null);
            setActivePreviewRenderId(null);
            setPendingStartTime(null);
        }
    }, [currentMatch.id]);

    // Track expired pre-signed URL recovery attempts to prevent infinite retry loops
    const videoRecoveryRef = useRef<{ attempts: number; lastAttemptAt: number; inFlight: boolean }>({
        attempts: 0,
        lastAttemptAt: 0,
        inFlight: false
    });

    const handleVideoCanPlay = useCallback(() => {
        videoRecoveryRef.current.attempts = 0;
    }, []);

    const handleVideoError = useCallback(async (e: React.SyntheticEvent<HTMLVideoElement>) => {
        const video = e.currentTarget;
        const now = Date.now();
        const tracker = videoRecoveryRef.current;

        if (tracker.inFlight) return;
        if (tracker.attempts >= MAX_VIDEO_RECOVERY_ATTEMPTS && (now - tracker.lastAttemptAt) < VIDEO_RECOVERY_COOLDOWN_MS) {
            return;
        }
        if ((now - tracker.lastAttemptAt) >= VIDEO_RECOVERY_COOLDOWN_MS) {
            tracker.attempts = 0;
        }

        tracker.inFlight = true;
        tracker.attempts += 1;
        tracker.lastAttemptAt = now;

        const resumeTime = !isNaN(video.currentTime) ? video.currentTime : 0;
        const shouldResume = !video.paused;

        try {
            const refreshed = await fetchMatch(currentMatch.id, { refreshUrls: true });

            // Merge only refreshed URL fields so any newer local event edits are preserved
            onMatchUpdated(prev => ({
                ...prev,
                video_url: refreshed.video_url ?? prev.video_url,
                preview_video_url: refreshed.preview_video_url ?? prev.preview_video_url,
                preview_resolutions: refreshed.preview_resolutions ?? prev.preview_resolutions,
                rendered_video_url: refreshed.rendered_video_url ?? prev.rendered_video_url,
                renders: prev.renders?.map(r => {
                    const updatedRender = refreshed.renders?.find(rr => rr.id === r.id);
                    return updatedRender?.video_url ? { ...r, video_url: updatedRender.video_url } : r;
                }) || refreshed.renders || []
            }));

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
                }
            } else {
                const refreshedMap: Record<string, string> = {
                    '480p': refreshed.preview_resolutions?.['480p'] || `/api/matches/${currentMatch.id}/preview?res=480p`,
                    '720p': refreshed.preview_resolutions?.['720p'] || refreshed.preview_video_url || `/api/matches/${currentMatch.id}/preview?res=720p`,
                    original: refreshed.preview_resolutions?.['original'] || refreshed.video_url || `/api/matches/${currentMatch.id}/stream`
                };
                resolutionUrlMapRef.current = refreshedMap;
                nextSrc = refreshedMap[selectedResolution] || refreshedMap['720p'] || refreshedMap.original;
                if (nextSrc && nextSrc !== activeVideoSrc) {
                    setPendingSeekTime(resumeTime);
                    setWasPlaying(shouldResume);
                    setActiveVideoSrc(nextSrc);
                }
            }
        } catch (err) {
            console.error('Failed to refresh expired video URL:', err);
        } finally {
            tracker.inFlight = false;
        }
    }, [currentMatch.id, activePreviewUrl, activePreviewRenderId, selectedResolution, activeVideoSrc, onMatchUpdated]);

    const handleSelectResolution = (resId: string) => {
        if (resId === selectedResolution) return;
        if (videoRef.current) {
            setPendingSeekTime(videoRef.current.currentTime);
            setWasPlaying(!videoRef.current.paused);
        }
        setSelectedResolution(resId);
        localStorage.setItem('tt_preferred_resolution', resId);
    };

    // Polling for active render jobs progress — keyed strictly on match ID + boolean active flag
    const hasActiveRender = Boolean(
        currentMatch.renders?.some(r => r.status === 'rendering' || r.status === 'pending')
    );

    useEffect(() => {
        if (!hasActiveRender) return;

        const interval = setInterval(async () => {
            try {
                const renders = await fetchMatchRenders(currentMatch.id);
                onMatchUpdated(prev => ({
                    ...prev,
                    renders
                }));
            } catch (err) {
                console.error('Render polling error:', err);
            }
        }, 2500);

        return () => clearInterval(interval);
    }, [currentMatch.id, hasActiveRender, onMatchUpdated]);

    // Debounced, sequenced autosave with out-of-order response protection
    const [saveStatus, setSaveStatus] = useState<'idle' | 'saving' | 'saved' | 'failed'>('idle');
    const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const savedResetTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const saveSeqRef = useRef<number>(0);
    const pendingEventsRef = useRef<MatchEvent[] | null>(null);
    const activeSaveControllerRef = useRef<AbortController | null>(null);
    const matchIdRef = useRef<string>(currentMatch.id);
    matchIdRef.current = currentMatch.id;

    const persistEventsNow = useCallback(async (
        eventsToSave: MatchEvent[],
        reqSeq: number,
        options?: { keepalive?: boolean }
    ) => {
        if (activeSaveControllerRef.current) {
            activeSaveControllerRef.current.abort();
        }
        const controller = options?.keepalive ? null : new AbortController();
        activeSaveControllerRef.current = controller;

        setSaveStatus('saving');
        try {
            const result = await saveMatchEvents(matchIdRef.current, eventsToSave, {
                signal: controller?.signal,
                keepalive: options?.keepalive
            });
            // Ignore stale out-of-order responses if newer local edits happened in the meantime
            if (reqSeq !== saveSeqRef.current) {
                return;
            }
            onMatchUpdated(prev => mergeMatchPreservingUrls(prev, result));
            setSaveStatus('saved');
            if (savedResetTimerRef.current) {
                clearTimeout(savedResetTimerRef.current);
            }
            savedResetTimerRef.current = setTimeout(() => {
                if (reqSeq === saveSeqRef.current) {
                    setSaveStatus('idle');
                }
            }, 2000);
        } catch (err: any) {
            if (err?.name === 'AbortError' || reqSeq !== saveSeqRef.current) {
                return;
            }
            console.error('Save failed:', err);
            setSaveStatus('failed');
        } finally {
            if (activeSaveControllerRef.current === controller) {
                activeSaveControllerRef.current = null;
            }
        }
    }, [onMatchUpdated]);

    const flushPendingSave = useCallback(async (options?: { keepalive?: boolean }) => {
        if (saveTimerRef.current) {
            clearTimeout(saveTimerRef.current);
            saveTimerRef.current = null;
        }
        const eventsToFlush = pendingEventsRef.current;
        if (!eventsToFlush) return;
        pendingEventsRef.current = null;
        await persistEventsNow(eventsToFlush, saveSeqRef.current, options);
    }, [persistEventsNow]);

    const autoSave = useCallback((updatedEvents: MatchEvent[], immediate: boolean = false) => {
        onMatchUpdated(prev => ({
            ...prev,
            events: updatedEvents
        }));

        const reqSeq = ++saveSeqRef.current;
        pendingEventsRef.current = updatedEvents;

        if (saveTimerRef.current) {
            clearTimeout(saveTimerRef.current);
            saveTimerRef.current = null;
        }

        if (immediate) {
            pendingEventsRef.current = null;
            void persistEventsNow(updatedEvents, reqSeq);
            return;
        }

        setSaveStatus('saving');
        saveTimerRef.current = setTimeout(() => {
            saveTimerRef.current = null;
            const latestEvents = pendingEventsRef.current;
            pendingEventsRef.current = null;
            if (latestEvents) {
                void persistEventsNow(latestEvents, saveSeqRef.current);
            }
        }, AUTOSAVE_DEBOUNCE_MS);
    }, [onMatchUpdated, persistEventsNow]);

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
            if (pendingEventsRef.current) {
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
        isActive: true,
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
        setIsRenderingJob(true);
        try {
            // Ensure any debounced event edits are persisted before rendering starts
            await flushPendingSave();
            const newJob = await createRenderJob(currentMatch.id, type, label, options);
            onMatchUpdated(prev => ({
                ...prev,
                renders: [...(prev.renders || []), newJob]
            }));
        } catch (err: any) {
            alert(err.message || 'Failed to start render job.');
        } finally {
            setIsRenderingJob(false);
        }
    };

    const handleDeleteRender = async (renderId: string) => {
        if (!window.confirm('Are you sure you want to delete this rendered video?')) return;
        try {
            await deleteRenderJob(currentMatch.id, renderId);
            const deleted = currentMatch.renders?.find(r => r.id === renderId);
            onMatchUpdated(prev => ({
                ...prev,
                renders: (prev.renders || []).filter(r => r.id !== renderId)
            }));
            if (activePreviewUrl && ((deleted && deleted.video_url === activePreviewUrl) || activePreviewRenderId === renderId)) {
                setActivePreviewUrl(null);
                setActivePreviewRenderId(null);
            }
        } catch (err: any) {
            alert(err.message || 'Failed to delete render job.');
        }
    };

    const handleCancelRender = async (renderId: string) => {
        try {
            await cancelRenderJob(currentMatch.id, renderId);
            const renders = await fetchMatchRenders(currentMatch.id);
            onMatchUpdated(prev => ({
                ...prev,
                renders
            }));
        } catch (err: any) {
            alert(err.message || 'Failed to cancel render job.');
        }
    };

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
        await flushPendingSave();
        if (videoRef.current) {
            videoRef.current.pause();
            videoRef.current.src = '';
        }
        onBack();
    };

    const handleSaveMetadata = async (updates: { name?: string; player1?: string; player2?: string; first_server?: 'player1' | 'player2' }) => {
        await flushPendingSave();
        const updated = await updateMatch(currentMatch.id, updates);
        onMatchUpdated(prev => mergeMatchPreservingUrls(prev, updated));
    };

    return (
        <div className="workspace-view">
            <WorkspaceHeader
                currentMatch={currentMatch}
                onBack={handleBackClick}
                onSaveMetadata={handleSaveMetadata}
                onLogout={onLogout}
            />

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
                            try {
                                await flushPendingSave();
                                const updated = await updateMatch(currentMatch.id, { first_server: fs });
                                onMatchUpdated(prev => mergeMatchPreservingUrls(prev, updated));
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
        </div>
    );
};
