"""
Public server-rendered Privacy Policy and Terms of Service pages for
Table Tennis Automator (https://jonsentt.site).

Served directly by FastAPI at `/privacy` and `/terms` without authentication so
users and Google OAuth / YouTube API verification crawlers can always inspect
them as static HTML over HTTP 200.
"""

from html import escape

APP_NAME = "Table Tennis Automator"
APP_DOMAIN = "jonsentt.site"
APP_URL = f"https://{APP_DOMAIN}"
CONTACT_EMAIL = "conhuang01@gmail.com"
EFFECTIVE_DATE = "December 21, 2026"

_SHARED_CSS = """
:root {
    --bg-primary: #070709;
    --bg-secondary: #0d0d12;
    --card-bg: #121218;
    --card-border: rgba(255, 255, 255, 0.08);
    --text-primary: #f3f4f6;
    --text-secondary: #9ca3af;
    --text-muted: #6b7280;
    --accent-blue-light: #60a5fa;
    --accent-blue-glow: rgba(59, 130, 246, 0.15);
    --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
    background: radial-gradient(circle at 50% 0%, #151522 0%, var(--bg-primary) 70%);
    color: var(--text-primary);
    font-family: var(--font-sans);
    min-height: 100vh;
    line-height: 1.65;
    padding: 2.5rem 1.25rem 4rem;
    -webkit-font-smoothing: antialiased;
}
.container {
    max-width: 820px;
    margin: 0 auto;
    background: var(--card-bg);
    border: 1px solid var(--card-border);
    border-radius: 14px;
    padding: 2.5rem 2.25rem;
}
.top-nav {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.75rem;
    padding-bottom: 1.25rem;
    margin-bottom: 1.75rem;
    border-bottom: 1px solid var(--card-border);
}
.brand {
    font-size: 1rem;
    font-weight: 700;
    color: var(--text-primary);
    text-decoration: none;
}
.nav-links {
    display: flex;
    gap: 1.1rem;
    font-size: 0.88rem;
}
a {
    color: var(--accent-blue-light);
    text-decoration: none;
}
a:hover {
    text-decoration: underline;
}
h1 {
    font-size: 1.85rem;
    font-weight: 700;
    margin-bottom: 0.4rem;
    color: var(--text-primary);
}
.meta {
    font-size: 0.85rem;
    color: var(--text-muted);
    margin-bottom: 1.75rem;
}
h2 {
    font-size: 1.15rem;
    font-weight: 600;
    color: var(--text-primary);
    margin: 1.75rem 0 0.6rem;
}
p {
    color: var(--text-secondary);
    font-size: 0.94rem;
    margin-bottom: 0.85rem;
}
ul {
    margin: 0.4rem 0 1rem 1.35rem;
    color: var(--text-secondary);
    font-size: 0.94rem;
}
li {
    margin-bottom: 0.45rem;
}
strong {
    color: var(--text-primary);
}
.callout {
    background: var(--accent-blue-glow);
    border: 1px solid rgba(59, 130, 246, 0.3);
    border-radius: 10px;
    padding: 1rem 1.15rem;
    margin: 1rem 0 1.25rem;
    font-size: 0.9rem;
    color: var(--text-secondary);
}
.footer {
    margin-top: 2.25rem;
    padding-top: 1.25rem;
    border-top: 1px solid var(--card-border);
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.75rem;
    font-size: 0.84rem;
    color: var(--text-muted);
}
@media (max-width: 600px) {
    .container { padding: 1.5rem 1.25rem; }
    h1 { font-size: 1.45rem; }
}
"""


def _render_shell(page_title: str, body_html: str) -> str:
    safe_title = escape(f"{page_title} - {APP_NAME}")
    safe_app = escape(APP_NAME)
    safe_email = escape(CONTACT_EMAIL)
    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{safe_title}</title>
    <style>{_SHARED_CSS}</style>
</head>
<body>
    <main class="container">
        <nav class="top-nav" aria-label="Legal page navigation">
            <a class="brand" href="/">{safe_app}</a>
            <div class="nav-links">
                <a href="/">Home</a>
                <a href="/privacy">Privacy Policy</a>
                <a href="/terms">Terms of Service</a>
            </div>
        </nav>
        {body_html}
        <footer class="footer">
            <span>&copy; {safe_app} ({escape(APP_DOMAIN)})</span>
            <span>Contact: <a href="mailto:{safe_email}">{safe_email}</a></span>
        </footer>
    </main>
</body>
</html>
"""


def render_privacy_policy_html() -> str:
    """Returns the complete public HTML Privacy Policy for Table Tennis Automator."""
    app = escape(APP_NAME)
    domain = escape(APP_DOMAIN)
    url = escape(APP_URL)
    email = escape(CONTACT_EMAIL)
    effective = escape(EFFECTIVE_DATE)

    body = f"""
        <h1>Privacy Policy</h1>
        <p class="meta">Effective Date: {effective} &middot; Website: <a href="{url}">{url}</a></p>

        <p>
            This Privacy Policy explains how <strong>{app}</strong> (available at
            <a href="{url}">{domain}</a>) accesses, uses, stores, and protects information when you
            upload table tennis match videos, tag rallies and highlights, render scored highlight
            videos, and optionally publish rendered videos directly to your YouTube channel.
        </p>

        <h2>1. Information We Access and Collect</h2>
        <ul>
            <li>
                <strong>Google Account Sign-In Information:</strong> When you sign in with Google,
                we receive your Google email address, display name, profile picture URL, and unique
                Google account identifier (<code>sub</code>) from your Google ID token. We use this
                information solely to authenticate you and keep your match library private to your account.
            </li>
            <li>
                <strong>Optional YouTube Upload Permission (<code>youtube.upload</code>):</strong>
                Only when you click <em>Upload to YouTube</em> on a rendered video do we request
                one-time permission via the <code>https://www.googleapis.com/auth/youtube.upload</code>
                scope to upload that specific video (along with the title, description, tags, and
                visibility setting you enter) directly to the YouTube channel you select. We do not
                request permission to read your private YouTube library, comments, subscriptions, or
                delete existing YouTube videos.
            </li>
            <li>
                <strong>Match Media and Scoring Data:</strong> We store the match metadata you enter
                (match title, player names, rally timestamps, scores, and highlight markers), the raw
                match videos you upload, preview transcodes, and rendered highlight/match videos you generate.
            </li>
        </ul>

        <h2>2. How We Use and Store Google &amp; YouTube User Data</h2>
        <ul>
            <li>
                <strong>Stateless YouTube Authorization (No Stored YouTube Tokens):</strong>
                Short-lived Google OAuth tokens or one-time authorization codes used to upload a video
                to YouTube are handled strictly in server memory for that single upload session and are
                <strong>never saved</strong> to our database, disk, browser storage, or application logs.
            </li>
            <li>
                <strong>Upload Result Links:</strong> After a YouTube upload completes, we save only
                the resulting YouTube video ID and watch/Studio URLs on your render record so you can
                open or manage your uploaded video directly from {app}.
            </li>
            <li>
                <strong>No Sale or Advertising Use:</strong> We never sell, rent, or transfer Google
                or YouTube user data to third parties for advertising, marketing, data brokering, or
                training generalized AI/ML models.
            </li>
        </ul>

        <div class="callout">
            <strong>Google API Services User Data Policy (Limited Use):</strong>
            {app}&rsquo;s use and transfer to any other app of information received from Google APIs
            will adhere to the
            <a href="https://developers.google.com/terms/api-services-user-data-policy" target="_blank" rel="noopener noreferrer">
                Google API Services User Data Policy
            </a>, including the Limited Use requirements.
        </div>

        <h2>3. YouTube API Services</h2>
        <p>
            {app} uses <strong>YouTube API Services</strong> to allow users to publish their rendered
            table tennis videos directly to YouTube. By using the YouTube upload feature, you also
            acknowledge the
            <a href="https://policies.google.com/privacy" target="_blank" rel="noopener noreferrer">
                Google Privacy Policy
            </a>
            and agree to be bound by the
            <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">
                YouTube Terms of Service
            </a>.
        </p>

        <h2>4. Infrastructure, Sharing, and Security</h2>
        <p>
            Match videos and metadata are stored privately in Amazon Web Services (Amazon S3 and
            Amazon DynamoDB) with account-level ownership checks so only your signed-in account can
            access or modify your matches. All browser, API, and cloud transfers are encrypted in
            transit using HTTPS/TLS. We only transmit data to AWS (to store and render your videos)
            and to Google/YouTube APIs (when you sign in or explicitly initiate a YouTube upload).
        </p>

        <h2>5. Data Retention, Deletion, and Revoking Access</h2>
        <ul>
            <li>
                <strong>Deleting Your Videos and Matches:</strong> You can delete individual rendered
                videos or entire matches at any time inside {app}. Deleting a match immediately deletes
                its metadata record and associated raw, preview, and rendered video files from storage.
            </li>
            <li>
                <strong>Account Deletion Requests:</strong> To request removal of all data associated
                with your account, email <a href="mailto:{email}">{email}</a> and we will process your
                request promptly.
            </li>
            <li>
                <strong>Revoking Google / YouTube Access:</strong> You may revoke {app}&rsquo;s access
                to your Google account or YouTube permissions at any time from your
                <a href="https://myaccount.google.com/permissions" target="_blank" rel="noopener noreferrer">
                    Google Security Settings
                </a>.
            </li>
        </ul>

        <h2>6. Changes to This Policy</h2>
        <p>
            We may update this Privacy Policy as {app} evolves. Any updates will be posted on this
            page with a revised effective date.
        </p>

        <h2>7. Contact</h2>
        <p>
            If you have questions about this Privacy Policy or how {app} handles your data, please
            contact us at <a href="mailto:{email}">{email}</a>.
        </p>
    """
    return _render_shell("Privacy Policy", body)


def render_terms_of_service_html() -> str:
    """Returns the complete public HTML Terms of Service for Table Tennis Automator."""
    app = escape(APP_NAME)
    url = escape(APP_URL)
    email = escape(CONTACT_EMAIL)
    effective = escape(EFFECTIVE_DATE)

    body = f"""
        <h1>Terms of Service</h1>
        <p class="meta">Effective Date: {effective} &middot; Website: <a href="{url}">{url}</a></p>

        <p>
            Welcome to <strong>{app}</strong>. By accessing or using <a href="{url}">{url}</a>, you
            agree to these Terms of Service and our <a href="/privacy">Privacy Policy</a>.
        </p>

        <h2>1. Description of Service</h2>
        <p>
            {app} is a web application that lets table tennis players and coaches upload match videos,
            log points and highlight rallies, render scored full-match or highlight videos with
            scoreboard overlays, and optionally upload rendered videos directly to their own YouTube
            channel.
        </p>

        <h2>2. YouTube API Services</h2>
        <div class="callout">
            {app} uses <strong>YouTube API Services</strong> for optional direct video publishing.
            By using {app}&rsquo;s YouTube upload feature, you agree to be bound by the
            <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">
                YouTube Terms of Service
            </a>.
        </div>

        <h2>3. Your Content and Acceptable Use</h2>
        <ul>
            <li>
                <strong>Ownership:</strong> You retain full ownership of all match videos, scoring
                logs, and rendered outputs you upload or create with {app}.
            </li>
            <li>
                <strong>Rights &amp; Responsibility:</strong> You confirm that you own or have all
                necessary rights and permissions to upload your match footage and publish it to
                YouTube, and that your content complies with applicable laws and YouTube&rsquo;s
                Community Guidelines.
            </li>
            <li>
                <strong>Prohibited Use:</strong> You agree not to misuse the service, attempt
                unauthorized access to other users&rsquo; matches, upload malicious files, or abuse
                rendering or YouTube upload quotas.
            </li>
        </ul>

        <h2>4. Beta Access and Availability</h2>
        <p>
            {app} may operate in beta with email-allowlisted access and usage limits (including daily
            YouTube API upload quotas enforced by Google). We may modify, suspend, or discontinue
            features at any time.
        </p>

        <h2>5. Disclaimer and Limitation of Liability</h2>
        <p>
            {app} is provided on an &ldquo;as is&rdquo; and &ldquo;as available&rdquo; basis without
            warranties of any kind. Please keep local backups of important original match footage. To
            the maximum extent permitted by law, {app} and its operators are not liable for any
            indirect, incidental, or consequential damages, including video loss or YouTube quota
            interruptions.
        </p>

        <h2>6. Changes and Contact</h2>
        <p>
            We may update these Terms of Service from time to time by posting the revised version on
            this page. For questions or support, contact <a href="mailto:{email}">{email}</a>.
        </p>
    """
    return _render_shell("Terms of Service", body)
