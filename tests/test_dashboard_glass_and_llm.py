"""Tests for macOS glass UI, orientation-aware wallpaper gallery, and portfolio-parity LLM discovery."""

import base64
from pathlib import Path

from starlette.testclient import TestClient

from src.dashboard import app as dashboard_app

# Minimal valid 1x1 transparent PNG
_VALID_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_VALID_PNG_BYTES = base64.b64decode(_VALID_PNG_B64)
_VALID_PNG_DATA_URL = f"data:image/png;base64,{_VALID_PNG_B64}"


def _auth_headers(monkeypatch, token: str = "test-glass-token") -> dict[str, str]:
    monkeypatch.setattr(dashboard_app.settings, "ADMIN_API_TOKEN", token)
    return {"Authorization": f"Bearer {token}"}


def test_llms_and_discovery_endpoints() -> None:
    client = TestClient(dashboard_app.app)

    llms = client.get("/llms.txt")
    assert llms.status_code == 200
    assert llms.headers["content-type"].startswith("text/markdown")
    assert "# Multi-Track Job Scout" in llms.text
    assert "https://jobs.sriomkar.com/llms-full.txt" in llms.text

    llms_full = client.get("/llms-full.txt")
    assert llms_full.status_code == 200
    assert llms_full.headers["content-type"].startswith("text/markdown")
    assert "# Multi-Track Job Scout" in llms_full.text
    assert "OAuth 2.1" in llms_full.text or "MCP" in llms_full.text

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    for bot in ("GPTBot", "ClaudeBot", "PerplexityBot", "Google-Extended"):
        assert bot in robots.text
    assert "Sitemap: https://jobs.sriomkar.com/sitemap.xml" in robots.text

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "application/xml" in sitemap.headers["content-type"]
    for loc in (
        "https://jobs.sriomkar.com/",
        "https://jobs.sriomkar.com/llms.txt",
        "https://jobs.sriomkar.com/llms-full.txt",
    ):
        assert loc in sitemap.text


def test_root_content_negotiation_markdown_vs_html() -> None:
    client = TestClient(dashboard_app.app)

    md_resp = client.get("/", headers={"Accept": "text/markdown"})
    assert md_resp.status_code == 200
    assert md_resp.headers["content-type"].startswith("text/markdown")
    assert md_resp.headers.get("x-content-source") == "llms-full.txt"
    assert "Accept" in md_resp.headers.get("vary", "")
    assert "/llms.txt" in md_resp.headers.get("link", "")
    assert "/llms-full.txt" in md_resp.headers.get("link", "")
    assert md_resp.text.lstrip().startswith("# Multi-Track Job Scout")

    html_resp = client.get(
        "/",
        headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
    )
    assert html_resp.status_code == 200
    assert html_resp.headers["content-type"].startswith("text/html")
    assert "Accept" in html_resp.headers.get("vary", "")
    assert "/llms.txt" in html_resp.headers.get("link", "")
    assert "/llms-full.txt" in html_resp.headers.get("link", "")
    assert 'type="application/ld+json"' in html_resp.text
    assert 'rel="alternate" type="text/markdown"' in html_resp.text


def test_backgrounds_gallery_discovery_and_pairing(tmp_path: Path, monkeypatch) -> None:
    bg_dir = tmp_path / "backgrounds"
    bg_dir.mkdir(parents=True)
    (bg_dir / "sierra-landscape.png").write_bytes(_VALID_PNG_BYTES)
    (bg_dir / "sierra-portrait.png").write_bytes(_VALID_PNG_BYTES)
    monkeypatch.setattr(dashboard_app, "BACKGROUNDS_DIR", bg_dir)

    client = TestClient(dashboard_app.app)
    resp = client.get("/api/backgrounds")
    assert resp.status_code == 200
    items = resp.json()["backgrounds"]
    ids = {item["id"] for item in items}

    for builtin_id in ("auto-nature", "glow", "forest", "fog", "rain", "mist"):
        assert builtin_id in ids

    assert "repo-pair-sierra" in ids
    sierra = next(item for item in items if item["id"] == "repo-pair-sierra")
    assert sierra["landscape_url"] == "/static/backgrounds/sierra-landscape.png"
    assert sierra["portrait_url"] == "/static/backgrounds/sierra-portrait.png"
    assert sierra["orientation"] == "auto"


def test_backgrounds_upload_auth_validation_and_persistence(tmp_path: Path, monkeypatch) -> None:
    bg_dir = tmp_path / "backgrounds"
    bg_dir.mkdir(parents=True)
    monkeypatch.setattr(dashboard_app, "BACKGROUNDS_DIR", bg_dir)

    client = TestClient(dashboard_app.app)

    # Requires token when ADMIN_API_TOKEN is configured
    monkeypatch.setattr(dashboard_app.settings, "ADMIN_API_TOKEN", "secret-token")
    unauth = client.post(
        "/api/backgrounds/upload",
        json={"filename": "sky.png", "orientation": "landscape", "data_url": _VALID_PNG_DATA_URL},
    )
    assert unauth.status_code == 401

    headers = _auth_headers(monkeypatch)

    # Rejects non-image payload
    bad_b64 = base64.b64encode(b"not-a-valid-png").decode("ascii")
    invalid = client.post(
        "/api/backgrounds/upload",
        headers=headers,
        json={
            "filename": "fake.png",
            "orientation": "landscape",
            "data_url": f"data:image/png;base64,{bad_b64}",
        },
    )
    assert invalid.status_code == 400

    # Accepts valid PNG and writes sanitized file into BACKGROUNDS_DIR
    created = client.post(
        "/api/backgrounds/upload",
        headers=headers,
        json={
            "filename": "../../Tahoe View!.png",
            "orientation": "portrait",
            "data_url": _VALID_PNG_DATA_URL,
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["success"] is True
    saved_file = bg_dir / "tahoe-view-portrait.png"
    assert saved_file.exists()
    assert saved_file.read_bytes() == _VALID_PNG_BYTES

    gallery = client.get("/api/backgrounds").json()["backgrounds"]
    assert any(item["portrait_url"] == "/static/backgrounds/tahoe-view-portrait.png" for item in gallery)


def test_dashboard_template_glass_modes_and_orientation_hooks() -> None:
    html = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "dashboard"
        / "templates"
        / "dashboard.html"
    ).read_text(encoding="utf-8")

    for snippet in (
        'data-glass="foggy"',
        'data-glass-option="clear"',
        'data-glass-option="frosted"',
        'data-glass-option="solid"',
        "dj-glass-tile",
        "dj-color-glass",
        "matchMedia('(orientation: portrait)')",
        "setWallpaperFit('cover')",
        "setWallpaperFit('contain')",
        "uploadWallpaperToRepo()",
    ):
        assert snippet in html
