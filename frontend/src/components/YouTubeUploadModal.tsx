import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
    AlertCircle,
    Globe,
    Info,
    Link2,
    Lock,
    Upload,
    X,
    Tv
} from 'lucide-react';
import { Match, RenderJob, YouTubePrivacyStatus } from '../types';
import { fetchAuthConfig, startYouTubeUpload } from '../services/api';
import { Badge, Button } from './ui';

const YOUTUBE_UPLOAD_SCOPE = 'https://www.googleapis.com/auth/youtube.upload';
const MAX_TITLE_LENGTH = 100;
const MAX_DESCRIPTION_LENGTH = 5000;
const GSI_LOAD_TIMEOUT_MS = 10000;

interface YouTubeUploadModalProps {
    isOpen: boolean;
    match: Match;
    renderJob: RenderJob | null;
    onClose: () => void;
    onUploadStarted: (updatedJob: RenderJob) => void;
}

function buildDefaultTitle(match: Match, renderJob: RenderJob): string {
    const base = `${match.name} - ${renderJob.label}`;
    return base.length <= MAX_TITLE_LENGTH ? base : `${base.slice(0, MAX_TITLE_LENGTH - 3).trimEnd()}...`;
}

function buildDefaultDescription(match: Match, renderJob: RenderJob): string {
    const lines: string[] = [
        `${match.name}`,
        `${match.player1} vs. ${match.player2}`,
        ''
    ];
    const modeLabel = renderJob.options.highlights_only ? 'Highlights Reel' : 'Full Scored Match';
    const totalRallies = match.events?.length || 0;
    const highlightCount = match.events?.filter((e) => e.isHighlight).length || 0;
    lines.push(`Format: ${modeLabel}`);
    if (totalRallies > 0) {
        lines.push(`Logged rallies: ${totalRallies} (${highlightCount} highlights)`);
    }
    lines.push('', 'Uploaded directly via Table Tennis Match Highlights.');
    return lines.join('\n').slice(0, MAX_DESCRIPTION_LENGTH);
}

function ensureGoogleGsiScript(): Promise<void> {
    return new Promise((resolve, reject) => {
        if (window.google?.accounts?.oauth2) {
            resolve();
            return;
        }

        const existing = document.getElementById('google-gsi-script') as HTMLScriptElement | null;
        if (existing) {
            const status = existing.dataset.gsiStatus;
            if (status === 'error') {
                existing.remove();
            } else {
                // If an existing script tag was injected elsewhere (e.g. GoogleLoginModal),
                // watch for load/error AND poll briefly with a bounded timeout so it can never hang.
                let settled = false;
                const finish = (err?: Error) => {
                    if (settled) return;
                    settled = true;
                    window.clearInterval(pollId);
                    window.clearTimeout(timeoutId);
                    existing.removeEventListener('load', onLoad);
                    existing.removeEventListener('error', onErr);
                    if (err) reject(err);
                    else resolve();
                };
                const onLoad = () => {
                    existing.dataset.gsiStatus = 'loaded';
                    if (window.google?.accounts?.oauth2) {
                        finish();
                    } else {
                        finish(new Error('Google Sign-In SDK loaded without OAuth2 support. Please refresh and try again.'));
                    }
                };
                const onErr = () => {
                    existing.dataset.gsiStatus = 'error';
                    existing.remove();
                    finish(new Error('Could not load Google Sign-In SDK. Check your internet connection or ad blocker.'));
                };
                const pollId = window.setInterval(() => {
                    if (window.google?.accounts?.oauth2) {
                        existing.dataset.gsiStatus = 'loaded';
                        finish();
                    }
                }, 150);
                const timeoutId = window.setTimeout(() => {
                    if (window.google?.accounts?.oauth2) {
                        finish();
                    } else {
                        existing.remove();
                        finish(new Error('Timed out loading Google Sign-In SDK. Please check your network or ad blocker and try again.'));
                    }
                }, GSI_LOAD_TIMEOUT_MS);

                existing.addEventListener('load', onLoad, { once: true });
                existing.addEventListener('error', onErr, { once: true });
                return;
            }
        }

        const script = document.createElement('script');
        script.src = 'https://accounts.google.com/gsi/client';
        script.id = 'google-gsi-script';
        script.dataset.gsiStatus = 'loading';
        script.async = true;
        script.defer = true;

        let settled = false;
        const timeoutId = window.setTimeout(() => {
            if (settled) return;
            settled = true;
            if (window.google?.accounts?.oauth2) {
                script.dataset.gsiStatus = 'loaded';
                resolve();
            } else {
                script.dataset.gsiStatus = 'error';
                script.remove();
                reject(new Error('Timed out loading Google Sign-In SDK. Please check your network or ad blocker and try again.'));
            }
        }, GSI_LOAD_TIMEOUT_MS);

        script.onload = () => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timeoutId);
            script.dataset.gsiStatus = 'loaded';
            resolve();
        };
        script.onerror = () => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timeoutId);
            script.dataset.gsiStatus = 'error';
            script.remove();
            reject(new Error('Could not load Google Sign-In SDK. Check your internet connection or ad blocker.'));
        };
        document.body.appendChild(script);
    });
}

const PRIVACY_OPTIONS: {
    value: YouTubePrivacyStatus;
    label: string;
    hint: string;
    icon: React.ReactNode;
}[] = [
    {
        value: 'unlisted',
        label: 'Unlisted',
        hint: 'Anyone with the link can watch',
        icon: <Link2 size={14} />
    },
    {
        value: 'private',
        label: 'Private',
        hint: 'Only you and invited viewers',
        icon: <Lock size={14} />
    },
    {
        value: 'public',
        label: 'Public',
        hint: 'Visible and searchable on YouTube',
        icon: <Globe size={14} />
    }
];

export const YouTubeUploadModal: React.FC<YouTubeUploadModalProps> = ({
    isOpen,
    match,
    renderJob,
    onClose,
    onUploadStarted
}) => {
    const [title, setTitle] = useState<string>('');
    const [description, setDescription] = useState<string>('');
    const [privacyStatus, setPrivacyStatus] = useState<YouTubePrivacyStatus>('unlisted');
    const [clientId, setClientId] = useState<string>(
        () => import.meta.env.VITE_GOOGLE_CLIENT_ID || (window as any).GOOGLE_CLIENT_ID || ''
    );
    const [authMode, setAuthMode] = useState<'code' | 'token'>('token');
    const [configLoaded, setConfigLoaded] = useState<boolean>(false);
    const [isAuthorizing, setIsAuthorizing] = useState<boolean>(false);
    const [error, setError] = useState<string | null>(null);

    // Keep latest props in refs so background match polling (which creates new match object references)
    // does not re-trigger form initialization or clear user edits / in-flight authorization state.
    const matchRef = useRef<Match>(match);
    matchRef.current = match;
    const renderJobRef = useRef<RenderJob | null>(renderJob);
    renderJobRef.current = renderJob;

    const defaultTags = useMemo(() => {
        const candidates = ['table tennis', 'ping pong', match.player1, match.player2, renderJob?.options.highlights_only ? 'highlights' : 'full match'];
        return candidates.map((t) => (t || '').trim()).filter(Boolean);
    }, [match.player1, match.player2, renderJob?.options.highlights_only]);

    const activeRenderId = renderJob?.id || null;

    useEffect(() => {
        if (!isOpen || !activeRenderId) return;
        const currentMatch = matchRef.current;
        const currentRender = renderJobRef.current;
        if (!currentRender) return;

        setTitle(currentRender.youtube_upload?.title || buildDefaultTitle(currentMatch, currentRender));
        setDescription(buildDefaultDescription(currentMatch, currentRender));
        const priorPrivacy = currentRender.youtube_upload?.privacy_status;
        if (priorPrivacy === 'private' || priorPrivacy === 'unlisted' || priorPrivacy === 'public') {
            setPrivacyStatus(priorPrivacy);
        } else {
            setPrivacyStatus('unlisted');
        }
        setError(null);
        setIsAuthorizing(false);
        setConfigLoaded(false);

        let cancelled = false;
        // Preload Google Identity Services SDK on modal open so popup trigger stays synchronous
        // within the user's click gesture (preventing browser popup blockers).
        void ensureGoogleGsiScript().catch(() => {
            // Surfaced if user clicks Submit and SDK is still unavailable
        });

        fetchAuthConfig()
            .then((cfg) => {
                if (cancelled) return;
                if (cfg.google_client_id) {
                    setClientId(cfg.google_client_id);
                }
                if (cfg.youtube_auth_mode === 'code' || cfg.youtube_auth_mode === 'token') {
                    setAuthMode(cfg.youtube_auth_mode);
                }
                setConfigLoaded(true);
            })
            .catch(() => {
                if (!cancelled) setConfigLoaded(true);
            });

        return () => {
            cancelled = true;
        };
    }, [isOpen, activeRenderId]);

    useEffect(() => {
        if (!isOpen) return;
        const onKeyDown = (e: KeyboardEvent) => {
            if (e.key === 'Escape' && !isAuthorizing) {
                onClose();
            }
        };
        window.addEventListener('keydown', onKeyDown);
        return () => window.removeEventListener('keydown', onKeyDown);
    }, [isOpen, isAuthorizing, onClose]);

    if (!isOpen || !renderJob) return null;

    const handleAuthorizeAndUpload = async (e: React.FormEvent) => {
        e.preventDefault();
        if (!configLoaded) return;

        const trimmedTitle = title.trim();
        if (!trimmedTitle) {
            setError('Please enter a video title for YouTube.');
            return;
        }
        if (!clientId) {
            setError('Google OAuth Client ID is not configured on this server. Set GOOGLE_CLIENT_ID to enable YouTube uploads.');
            return;
        }

        setError(null);
        setIsAuthorizing(true);

        if (!window.google?.accounts?.oauth2) {
            try {
                await ensureGoogleGsiScript();
            } catch (err: any) {
                setIsAuthorizing(false);
                setError(err?.message || 'Could not initialize Google Sign-In.');
                return;
            }
        }

        const oauth2 = window.google?.accounts?.oauth2;
        if (!oauth2) {
            setIsAuthorizing(false);
            setError('Google OAuth client is unavailable. Please refresh the page and try again.');
            return;
        }

        const submitToBackend = async (authPayload: { auth_code?: string; access_token?: string }) => {
            try {
                const updatedJob = await startYouTubeUpload(match.id, renderJob.id, {
                    title: trimmedTitle,
                    description: description.trim(),
                    privacy_status: privacyStatus,
                    tags: defaultTags,
                    ...authPayload
                });
                onUploadStarted(updatedJob);
                onClose();
            } catch (err: any) {
                setError(err?.message || 'Failed to start YouTube upload.');
            } finally {
                setIsAuthorizing(false);
            }
        };

        const handleGsiError = (gsiErr: any) => {
            setIsAuthorizing(false);
            if (gsiErr?.type === 'popup_closed') {
                setError('Google authorization window was closed before completing sign-in.');
            } else if (gsiErr?.type === 'popup_failed_to_open') {
                setError('Popup was blocked by your browser. Please allow popups for this site and try again.');
            } else {
                setError('Google authorization could not be completed. Please try again.');
            }
        };

        if (authMode === 'code' && typeof oauth2.initCodeClient === 'function') {
            const codeClient = oauth2.initCodeClient({
                client_id: clientId,
                scope: YOUTUBE_UPLOAD_SCOPE,
                ux_mode: 'popup',
                callback: (response: any) => {
                    if (response?.error) {
                        setIsAuthorizing(false);
                        setError(
                            response.error === 'access_denied'
                                ? 'YouTube upload permission was declined.'
                                : `Google authorization error: ${response.error}`
                        );
                        return;
                    }
                    if (!response?.code) {
                        setIsAuthorizing(false);
                        setError('Google did not return an authorization code. Please try again.');
                        return;
                    }
                    void submitToBackend({ auth_code: response.code });
                },
                error_callback: handleGsiError
            });
            codeClient.requestCode();
        } else if (typeof oauth2.initTokenClient === 'function') {
            const tokenClient = oauth2.initTokenClient({
                client_id: clientId,
                scope: YOUTUBE_UPLOAD_SCOPE,
                callback: (response: any) => {
                    if (response?.error) {
                        setIsAuthorizing(false);
                        setError(
                            response.error === 'access_denied'
                                ? 'YouTube upload permission was declined.'
                                : `Google authorization error: ${response.error}`
                        );
                        return;
                    }
                    if (!response?.access_token) {
                        setIsAuthorizing(false);
                        setError('Google did not return an access token. Please try again.');
                        return;
                    }
                    void submitToBackend({ access_token: response.access_token });
                },
                error_callback: handleGsiError
            });
            tokenClient.requestAccessToken({});
        } else {
            setIsAuthorizing(false);
            setError('Google OAuth popup flow is not available in this browser.');
        }
    };

    const selectedPrivacyMeta = PRIVACY_OPTIONS.find((opt) => opt.value === privacyStatus);

    return (
        <div
            className="modal-backdrop"
            role="dialog"
            aria-modal="true"
            aria-labelledby="youtube-upload-modal-title"
            onClick={() => {
                if (!isAuthorizing) onClose();
            }}
        >
            <div className="modal-content youtube-upload-modal" onClick={(e) => e.stopPropagation()}>
                <div className="modal-header">
                    <div className="youtube-modal-title-group">
                        <span className="youtube-modal-icon-badge">
                            <Tv size={20} />
                        </span>
                        <div>
                            <h2 id="youtube-upload-modal-title">Publish to YouTube</h2>
                            <p className="youtube-modal-subtitle">
                                Streams directly from cloud storage to your YouTube channel
                            </p>
                        </div>
                    </div>
                    <Button
                        variant="ghost"
                        size="sm"
                        aria-label="Close YouTube upload dialog"
                        onClick={onClose}
                        disabled={isAuthorizing}
                        icon={<X size={18} />}
                    />
                </div>

                <form onSubmit={handleAuthorizeAndUpload} className="modal-body youtube-modal-body">
                    <div className="youtube-render-summary">
                        <span className="youtube-render-summary-label">{renderJob.label}</span>
                        <Badge variant="live">
                            {renderJob.options.highlights_only ? 'Highlights Reel' : 'Full Match'}
                        </Badge>
                    </div>

                    {error && (
                        <div className="youtube-modal-error" role="alert">
                            <AlertCircle size={16} className="youtube-inline-icon" />
                            <span>{error}</span>
                        </div>
                    )}

                    {configLoaded && !clientId && (
                        <div className="youtube-modal-warning">
                            <Info size={16} className="youtube-inline-icon" />
                            <span>
                                <strong>Setup required:</strong> Configure <code>GOOGLE_CLIENT_ID</code> on the backend
                                and enable <strong>YouTube Data API v3</strong> in Google Cloud Console to authorize uploads.
                            </span>
                        </div>
                    )}

                    <div className="form-group youtube-form-group">
                        <div className="youtube-field-header">
                            <label htmlFor="youtube-video-title">Video Title</label>
                            <span className="youtube-char-counter">
                                {title.length}/{MAX_TITLE_LENGTH}
                            </span>
                        </div>
                        <input
                            id="youtube-video-title"
                            type="text"
                            className="youtube-text-input"
                            value={title}
                            maxLength={MAX_TITLE_LENGTH}
                            onChange={(e) => setTitle(e.target.value)}
                            placeholder="e.g. Club Open Finals - Highlights"
                            required
                            disabled={isAuthorizing}
                        />
                    </div>

                    <div className="form-group youtube-form-group">
                        <div className="youtube-field-header">
                            <label htmlFor="youtube-video-description">Description</label>
                            <span className="youtube-char-counter">
                                {description.length}/{MAX_DESCRIPTION_LENGTH}
                            </span>
                        </div>
                        <textarea
                            id="youtube-video-description"
                            className="youtube-textarea"
                            rows={4}
                            value={description}
                            maxLength={MAX_DESCRIPTION_LENGTH}
                            onChange={(e) => setDescription(e.target.value)}
                            placeholder="Add match details, players, or tournament info..."
                            disabled={isAuthorizing}
                        />
                    </div>

                    <div className="form-group youtube-form-group">
                        <label>Visibility</label>
                        <div className="youtube-privacy-grid">
                            {PRIVACY_OPTIONS.map((option) => (
                                <Button
                                    key={option.value}
                                    variant="secondary"
                                    size="sm"
                                    className={`youtube-privacy-option ${privacyStatus === option.value ? 'active' : ''}`}
                                    onClick={() => setPrivacyStatus(option.value)}
                                    disabled={isAuthorizing}
                                    icon={option.icon}
                                >
                                    {option.label}
                                </Button>
                            ))}
                        </div>
                        {selectedPrivacyMeta && (
                            <span className="youtube-field-hint">{selectedPrivacyMeta.hint}</span>
                        )}
                    </div>

                    <div className="youtube-info-callout">
                        <Info size={15} className="youtube-inline-icon" />
                        <div className="youtube-info-callout-text">
                            <strong>One-time Google authorization:</strong> You will choose which YouTube channel to
                            publish to in a Google popup. No YouTube tokens are saved on our server. While in beta,
                            YouTube may initially set API uploads to <strong>Private</strong> — you can switch to
                            Unlisted or Public in one click from the YouTube Studio link once uploaded.
                        </div>
                    </div>

                    <div className="youtube-modal-actions">
                        <Button
                            variant="secondary"
                            size="md"
                            onClick={onClose}
                            disabled={isAuthorizing}
                        >
                            Cancel
                        </Button>
                        <Button
                            type="submit"
                            variant="primary"
                            size="md"
                            className="youtube-submit-btn"
                            isLoading={isAuthorizing}
                            disabled={!configLoaded || !title.trim() || !clientId}
                            icon={<Upload size={15} />}
                        >
                            {isAuthorizing
                                ? 'Authorizing with Google...'
                                : !configLoaded
                                    ? 'Loading Google Config...'
                                    : 'Authorize & Upload to YouTube'}
                        </Button>
                    </div>
                </form>
            </div>
        </div>
    );
};
