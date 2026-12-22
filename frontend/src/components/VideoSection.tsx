import { forwardRef, useState, useEffect, useRef } from 'react';
import { Match } from '../types';
import { Badge, Button } from './ui';
import { Film, Sliders, Monitor, ChevronDown, Check, AlertTriangle, RefreshCw, Loader2 } from 'lucide-react';

export interface ResolutionOption {
    id: string;
    label: string;
    url: string;
}

interface VideoSectionProps {
    src: string;
    match: Match;
    activePreviewUrl?: string | null;
    selectedResolution?: string;
    onSelectResolution?: (resolutionId: string) => void;
    availableResolutions?: ResolutionOption[];
    pendingSeekTime?: number | null;
    wasPlaying?: boolean;
    onSeekRestored?: () => void;
    onRetryVideo?: () => Promise<void> | void;
    onVideoError?: (e: React.SyntheticEvent<HTMLVideoElement>) => Promise<boolean> | boolean | void;
    onVideoCanPlay?: () => void;
}

export const VideoSection = forwardRef<HTMLVideoElement, VideoSectionProps>(({
    src,
    match,
    activePreviewUrl,
    selectedResolution = '720p',
    onSelectResolution,
    availableResolutions = [],
    pendingSeekTime,
    wasPlaying,
    onSeekRestored,
    onRetryVideo,
    onVideoError,
    onVideoCanPlay
}, ref) => {
    const [detectedWidth, setDetectedWidth] = useState<number | null>(null);
    const [detectedHeight, setDetectedHeight] = useState<number | null>(null);
    const [isMenuOpen, setIsMenuOpen] = useState<boolean>(false);
    const [playbackError, setPlaybackError] = useState<boolean>(false);
    const [isRetrying, setIsRetrying] = useState<boolean>(false);
    const dropdownRef = useRef<HTMLDivElement>(null);
    const latestSrcRef = useRef<string>(src);
    latestSrcRef.current = src;

    // Clear playback error whenever video source changes
    useEffect(() => {
        setPlaybackError(false);
    }, [src]);

    // Close resolution menu on outside click
    useEffect(() => {
        const handleClickOutside = (e: MouseEvent) => {
            if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
                setIsMenuOpen(false);
            }
        };
        if (isMenuOpen) {
            document.addEventListener('mousedown', handleClickOutside);
        }
        return () => {
            document.removeEventListener('mousedown', handleClickOutside);
        };
    }, [isMenuOpen]);

    const handleLoadedMetadata = (e: React.SyntheticEvent<HTMLVideoElement>) => {
        const video = e.currentTarget;
        setPlaybackError(false);
        if (video.videoWidth && video.videoHeight) {
            setDetectedWidth(video.videoWidth);
            setDetectedHeight(video.videoHeight);
        }

        // Restore playback position on resolution switch
        if (pendingSeekTime !== null && pendingSeekTime !== undefined) {
            video.currentTime = pendingSeekTime;
            if (wasPlaying) {
                video.play().catch(() => {});
            }
            onSeekRestored?.();
        }
    };

    const handleCanPlay = () => {
        setPlaybackError(false);
        onVideoCanPlay?.();
    };

    const handleVideoError = async (e: React.SyntheticEvent<HTMLVideoElement>) => {
        const failedSrc = src;
        const recovered = await onVideoError?.(e);
        if (!recovered && latestSrcRef.current === failedSrc) {
            setPlaybackError(true);
        }
    };

    const handleRetryClick = async () => {
        setIsRetrying(true);
        setPlaybackError(false);
        try {
            await onRetryVideo?.();
        } finally {
            setIsRetrying(false);
        }
    };

    const isPreviewPending = !activePreviewUrl
        && !match.preview_video_480p_filename
        && !match.preview_video_filename;

    const width = match.width || detectedWidth;
    const height = match.height || detectedHeight;

    const getResolutionLabel = () => {
        if (!width || !height) return '1080p (1920×1080)';
        const label = height >= 2160 ? '4K' : height >= 1440 ? '1440p' : height >= 1080 ? '1080p' : height >= 720 ? '720p' : `${height}p`;
        return `${width}×${height} (${label})`;
    };

    const origRes = getResolutionLabel();

    // Clean label for current selected resolution without parentheses
    const currentOpt = availableResolutions.find(r => r.id === selectedResolution);
    const displayResLabel = currentOpt ? currentOpt.label : (selectedResolution === 'original' ? 'Original' : selectedResolution);

    return (
        <div className="video-card">
            <div className="video-resolution-bar">
                <div className="video-res-left">
                    {activePreviewUrl ? (
                        <Badge variant="rendering" icon={<Film size={12} />}>
                            Render Preview
                        </Badge>
                    ) : (
                        <>
                            <div className="resolution-selector-container" ref={dropdownRef}>
                                <button
                                    type="button"
                                    className="resolution-selector-btn"
                                    onClick={() => setIsMenuOpen(!isMenuOpen)}
                                    title="Change preview playback resolution"
                                    aria-label="Change preview playback resolution"
                                >
                                    <Sliders size={12} className="res-icon" />
                                    <span>Preview: {displayResLabel}</span>
                                    <ChevronDown size={11} className={`res-chevron ${isMenuOpen ? 'open' : ''}`} />
                                </button>
                                {isMenuOpen && (
                                    <div className="resolution-dropdown-menu">
                                        <div className="resolution-dropdown-header">Resolution</div>
                                        {availableResolutions.map((opt) => (
                                            <button
                                                key={opt.id}
                                                type="button"
                                                className={`resolution-dropdown-item ${selectedResolution === opt.id ? 'active' : ''}`}
                                                onClick={() => {
                                                    onSelectResolution?.(opt.id);
                                                    setIsMenuOpen(false);
                                                }}
                                            >
                                                <span>{opt.label}</span>
                                                {selectedResolution === opt.id && (
                                                    <Check size={12} className="res-check-icon" />
                                                )}
                                            </button>
                                        ))}
                                    </div>
                                )}
                            </div>
                            {detectedWidth && detectedHeight && (
                                <span className="stream-res-tag" title={`Active stream playback dimensions: ${detectedWidth}×${detectedHeight}`}>
                                    {detectedWidth}×{detectedHeight}
                                </span>
                            )}
                        </>
                    )}
                </div>
                <div className="video-res-right" title="Final renders will be cut directly from your full original resolution source video">
                    <Monitor size={13} className="res-monitor-icon" />
                    <span className="source-res-label">
                        Original Source: <strong>{origRes}</strong>
                    </span>
                    <span className="source-render-cut-note">
                        (Final render is cut from original)
                    </span>
                </div>
            </div>
            <div className="video-viewport-wrapper">
                <video
                    ref={ref}
                    src={src}
                    controls
                    preload="auto"
                    className="video-player"
                    onLoadedMetadata={handleLoadedMetadata}
                    onError={handleVideoError}
                    onCanPlay={handleCanPlay}
                />
                {playbackError && (
                    <div className="video-error-overlay" role="alert">
                        <div className="video-error-card">
                            <Badge
                                variant={isPreviewPending ? 'warning' : 'failed'}
                                icon={isPreviewPending ? <Loader2 size={12} className="spin-icon" /> : <AlertTriangle size={12} />}
                            >
                                {isPreviewPending ? 'Preparing Web Preview' : 'Playback Error'}
                            </Badge>
                            <h4 className="video-error-title">
                                {isPreviewPending
                                    ? 'Browser-compatible preview is being generated'
                                    : 'Unable to play video stream'}
                            </h4>
                            <p className="video-error-message">
                                {isPreviewPending
                                    ? 'This source video format (such as HEVC/HDR .mov) could not be decoded directly in your browser. A web-compatible MP4 preview is being generated in the background — try again shortly.'
                                    : 'The browser could not load or decode this video stream. Try reloading or switching to 480p preview.'}
                            </p>
                            <div className="video-error-actions">
                                <Button
                                    variant="primary"
                                    size="sm"
                                    icon={<RefreshCw size={14} />}
                                    isLoading={isRetrying}
                                    onClick={handleRetryClick}
                                >
                                    {isRetrying ? 'Checking...' : 'Retry Playback'}
                                </Button>
                                {!activePreviewUrl && selectedResolution !== '480p' && onSelectResolution && (
                                    <Button
                                        variant="secondary"
                                        size="sm"
                                        onClick={() => onSelectResolution('480p')}
                                    >
                                        Switch to 480p
                                    </Button>
                                )}
                            </div>
                        </div>
                    </div>
                )}
            </div>
        </div>
    );
});

VideoSection.displayName = 'VideoSection';

