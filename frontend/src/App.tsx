import { useState, useEffect, useCallback, useRef } from 'react';
import { Match } from './types';
import { fetchMatches, fetchMatch, deleteMatch, verifyAuthToken } from './services/api';
import { DashboardView } from './components/DashboardView';
import { WorkspaceView } from './components/WorkspaceView';
import { GoogleLoginModal } from './components/GoogleLoginModal';
import './index.css';

export function App() {
    const [matches, setMatches] = useState<Match[]>([]);
    const [currentMatch, setCurrentMatch] = useState<Match | null>(null);
    const currentMatchIdRef = useRef<string | null>(null);
    currentMatchIdRef.current = currentMatch?.id ?? null;
    const [loading, setLoading] = useState(true);
    const [needsAuth, setNeedsAuth] = useState(false);
    const [authError, setAuthError] = useState<string | null>(null);

    const navigateTo = (path: string) => {
        if (window.location.pathname !== path) {
            window.history.pushState({}, '', path);
        }
    };

    const POST_LOGIN_REDIRECT_KEY = 'post_login_redirect';

    const saveRedirectIfDeepLink = (path: string) => {
        if (path.startsWith('/matches/') && path.length > '/matches/'.length) {
            sessionStorage.setItem(POST_LOGIN_REDIRECT_KEY, path);
        }
    };

    const handleLogout = () => {
        sessionStorage.removeItem('beta_id_token');
        localStorage.removeItem('beta_id_token');
        sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
        setNeedsAuth(true);
        setCurrentMatch(null);
        setMatches([]);
        navigateTo('/login');
    };

    const syncRouteFromPath = useCallback(async () => {
        const path = window.location.pathname;

        if (needsAuth) {
            saveRedirectIfDeepLink(path);
            if (path !== '/' && path !== '/login') navigateTo('/');
            return;
        }

        if (path.startsWith('/matches/')) {
            const matchId = path.split('/matches/')[1]?.split('/')[0];
            if (matchId) {
                try {
                    const match = await fetchMatch(matchId);
                    setCurrentMatch(match);
                    setNeedsAuth(false);
                    return;
                } catch (err: any) {
                    console.error('Failed to load deep-linked match:', err);
                    const msg = String(err?.message || '').toLowerCase();
                    if (
                        err?.status === 401
                        || err?.status === 403
                        || msg.includes('authentication required')
                        || msg.includes('access denied')
                        || msg.includes('expired')
                    ) {
                        saveRedirectIfDeepLink(path);
                        setNeedsAuth(true);
                        navigateTo('/login');
                        return;
                    }
                }
            }
        }

        if (path === '/login') {
            if (!needsAuth) {
                navigateTo('/matches');
            }
        } else if (path === '/' || path === '/matches') {
            setCurrentMatch(null);
            if (path !== '/matches') navigateTo('/matches');
        }
    }, [needsAuth]);

    const loadMatchesList = useCallback(async () => {
        const initialPath = window.location.pathname;
        try {
            const data = await fetchMatches();
            setMatches(data);
            setNeedsAuth(false);
            setAuthError(null);
            
            const path = window.location.pathname;
            if (path === '/' || path === '/login') {
                navigateTo('/matches');
            } else if (path.startsWith('/matches/')) {
                const matchId = path.split('/matches/')[1]?.split('/')[0];
                if (matchId) {
                    try {
                        const fullMatch = await fetchMatch(matchId);
                        setCurrentMatch(fullMatch);
                    } catch (e) {
                        const match = data.find(m => m.id === matchId);
                        if (match) {
                            setCurrentMatch(match);
                        } else {
                            setCurrentMatch(null);
                            navigateTo('/matches');
                        }
                    }
                }
            }
        } catch (err: any) {
            console.error('Failed to load matches:', err);
            saveRedirectIfDeepLink(initialPath);
            setNeedsAuth(true);
            if (initialPath !== '/' && initialPath !== '/login') {
                navigateTo('/');
            }
        } finally {
            setLoading(false);
        }
    }, []);

    useEffect(() => {
        loadMatchesList();
    }, [loadMatchesList]);

    useEffect(() => {
        const handlePopState = () => {
            syncRouteFromPath();
        };
        window.addEventListener('popstate', handlePopState);
        return () => window.removeEventListener('popstate', handlePopState);
    }, [syncRouteFromPath]);

    const handleLoginSuccess = async (idToken: string) => {
        try {
            sessionStorage.setItem('beta_id_token', idToken);
            localStorage.setItem('beta_id_token', idToken);
            setAuthError(null);
            await verifyAuthToken(idToken);
            setNeedsAuth(false);
            const savedRedirect = sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
            sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
            const targetPath = (savedRedirect && savedRedirect.startsWith('/matches/'))
                ? savedRedirect
                : '/matches';
            navigateTo(targetPath);
            await loadMatchesList();
        } catch (err: any) {
            setAuthError(err.message || 'Access Denied: Your email is not authorized for this Beta.');
        }
    };

    const handleSelectMatch = async (matchId: string) => {
        try {
            const match = await fetchMatch(matchId);
            if (!match.video_filename) {
                alert('This match does not have an uploaded video yet. Please complete the video upload first.');
                return;
            }
            setCurrentMatch(match);
            navigateTo(`/matches/${matchId}`);
        } catch (err: any) {
            alert(err.message || 'Error entering match workspace.');
        }
    };

    const handleDeleteMatch = async (matchId: string) => {
        if (!window.confirm('Are you sure you want to delete this match and its video files?')) {
            return;
        }

        try {
            await deleteMatch(matchId);
            if (currentMatch?.id === matchId) {
                setCurrentMatch(null);
                navigateTo('/matches');
            }
            await loadMatchesList();
        } catch (err: any) {
            alert(err.message || 'Could not delete match.');
        }
    };

    const handleMatchUpdated = useCallback((
        updater: Match | ((prev: Match) => Match),
        targetMatchId?: string
    ) => {
        if (typeof updater === 'function') {
            const matchId = targetMatchId ?? currentMatchIdRef.current;
            setCurrentMatch(prev => {
                if (!prev) return prev;
                if (matchId && prev.id !== matchId) return prev;
                return updater(prev);
            });
            if (matchId) {
                setMatches(prevList => prevList.map(m => (m.id === matchId ? updater(m) : m)));
            }
        } else {
            const matchId = targetMatchId ?? updater.id;
            setCurrentMatch(prev => (prev && prev.id !== matchId ? prev : updater));
            setMatches(prevList => prevList.map(m => (m.id === matchId ? updater : m)));
        }
    }, []);

    if (loading) {
        return (
            <div className="loading-screen">
                <div className="spinner" />
                <p>Loading Table Tennis Editor...</p>
            </div>
        );
    }

    return (
        <div className={`app-container ${currentMatch ? 'workspace-active' : ''}`}>
            {needsAuth ? (
                <GoogleLoginModal
                    onLoginSuccess={handleLoginSuccess}
                    errorMessage={authError}
                />
            ) : currentMatch ? (
                <WorkspaceView
                    currentMatch={currentMatch}
                    onBack={() => {
                        setCurrentMatch(null);
                        navigateTo('/matches');
                        loadMatchesList();
                    }}
                    onMatchUpdated={handleMatchUpdated}
                    onLogout={handleLogout}
                />
            ) : (
                <DashboardView
                    matches={matches}
                    onRefreshMatches={loadMatchesList}
                    onSelectMatch={handleSelectMatch}
                    onDeleteMatch={handleDeleteMatch}
                    onLogout={handleLogout}
                />
            )}
        </div>
    );
}

export default App;
