from fastapi.testclient import TestClient

from app.main import app


def test_privacy_policy_public_and_oauth_compliant(monkeypatch):
    """Privacy Policy must be publicly accessible (HTTP 200) even when beta auth is enabled."""
    monkeypatch.setenv("DISABLE_AUTH", "false")
    monkeypatch.setenv("ALLOWED_BETA_EMAILS", "authorized@example.com")

    client = TestClient(app)
    res = client.get("/privacy", follow_redirects=False)
    assert res.status_code == 200
    assert "text/html" in res.headers.get("content-type", "")

    html = res.text
    assert "Table Tennis Automator" in html
    assert "jonsentt.site" in html
    assert "conhuang01@gmail.com" in html
    assert "https://www.googleapis.com/auth/youtube.upload" in html
    assert "https://developers.google.com/terms/api-services-user-data-policy" in html
    assert "https://policies.google.com/privacy" in html
    assert "https://www.youtube.com/t/terms" in html
    assert "https://myaccount.google.com/permissions" in html


def test_terms_of_service_public_and_youtube_compliant(monkeypatch):
    """Terms of Service must be publicly accessible (HTTP 200) even when beta auth is enabled."""
    monkeypatch.setenv("DISABLE_AUTH", "false")
    monkeypatch.setenv("ALLOWED_BETA_EMAILS", "authorized@example.com")

    client = TestClient(app)
    res = client.get("/terms", follow_redirects=False)
    assert res.status_code == 200
    assert "text/html" in res.headers.get("content-type", "")

    html = res.text
    assert "Table Tennis Automator" in html
    assert "jonsentt.site" in html
    assert "conhuang01@gmail.com" in html
    assert "https://www.youtube.com/t/terms" in html
    assert 'href="/privacy"' in html


def test_homepage_returns_200_without_redirect_when_auth_enabled(monkeypatch):
    """Homepage / must return HTTP 200 directly without redirecting when beta auth is enabled."""
    monkeypatch.setenv("DISABLE_AUTH", "false")
    monkeypatch.setenv("ALLOWED_BETA_EMAILS", "authorized@example.com")

    client = TestClient(app)
    res = client.get("/", follow_redirects=False)
    assert res.status_code == 200
