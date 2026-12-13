"""Tests for the website module. Run: pip install pytest && pytest -q"""
import io
import json
import os
import sqlite3
import sys
import zipfile

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from argus_sites import SiteManager  # noqa: E402

GOOD = """<!DOCTYPE html><html><head><title>Joe's Plumbing</title>
<meta name="viewport" content="width=device-width"><meta name="description" content="x"></head>
<body><img src="a.jpg" alt="van"></body></html>"""


def make(tmp_path, token="tok", handler=None):
    db = str(tmp_path / "t.db")

    def conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    client = httpx.Client(transport=httpx.MockTransport(handler)) if handler else None
    demo = tmp_path / "demos"
    demo.mkdir()
    return SiteManager(str(demo), conn, netlify_token=token, http_client=client), demo


def test_snapshot_and_revert(tmp_path):
    sm, demo = make(tmp_path)
    (demo / "joes.html").write_text("v1")
    sm.snapshot("joes")
    (demo / "joes.html").write_text("v2")
    assert len(sm.list_versions("joes")) == 1
    sm.revert("joes")
    assert (demo / "joes.html").read_text() == "v1"
    assert len(sm.list_versions("joes")) == 2  # the revert saved v2 first


def test_revert_unknown_version(tmp_path):
    sm, demo = make(tmp_path)
    (demo / "joes.html").write_text("v1")
    sm.snapshot("joes")
    assert "not found" in sm.revert("joes", "nope.html")


def test_checks(tmp_path):
    sm, demo = make(tmp_path)
    (demo / "good.html").write_text(GOOD)
    assert sm.check("good") == {"errors": [], "warnings": []}
    (demo / "bad.html").write_text("<html><title></title><p>Lorem ipsum</p><img src=x></html>")
    r = sm.check("bad")
    assert r["errors"] and any("lorem" in w for w in r["warnings"])
    assert any("alt" in w for w in r["warnings"])


def test_slug_cannot_escape_directory(tmp_path):
    sm, _ = make(tmp_path)
    assert os.path.dirname(sm.site_path("../../etc/passwd")) == sm.demo_dir


def test_export_zip(tmp_path):
    sm, demo = make(tmp_path)
    (demo / "good.html").write_text(GOOD)
    z = zipfile.ZipFile(io.BytesIO(sm.export_zip("good")))
    assert z.namelist() == ["index.html"]


def test_publish_requires_token(tmp_path):
    sm, demo = make(tmp_path, token="")
    (demo / "good.html").write_text(GOOD)
    assert "NETLIFY_AUTH_TOKEN" in sm.publish("good")


def test_publish_blocked_by_errors(tmp_path):
    calls = []
    sm, demo = make(tmp_path, handler=lambda r: calls.append(r) or httpx.Response(500))
    (demo / "bad.html").write_text("<p>no html</p>")
    assert "Fix the errors" in sm.publish("bad")
    assert calls == []


def test_publish_creates_site_then_reuses_it(tmp_path):
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, req.headers.get("content-type")))
        assert req.headers["authorization"] == "Bearer tok"
        if req.url.path == "/api/v1/sites":
            return httpx.Response(201, json={"id": "site1", "ssl_url": "https://x.netlify.app", "admin_url": "https://app.netlify.com/x"})
        return httpx.Response(200, json={"id": "dep1", "state": "uploaded"})

    sm, demo = make(tmp_path, handler=handler)
    (demo / "good.html").write_text(GOOD)
    out = sm.publish("good")
    assert "https://x.netlify.app" in out
    assert calls[0][:2] == ("POST", "/api/v1/sites")
    assert calls[1] == ("POST", "/api/v1/sites/site1/deploys", "application/zip")
    sm.publish("good")
    assert [c[1] for c in calls[2:]] == ["/api/v1/sites/site1/deploys"]  # no second site created
    assert sm.get_deployment("good")["url"] == "https://x.netlify.app"


def test_publish_warnings_gate(tmp_path):
    sm, demo = make(tmp_path, handler=lambda r: httpx.Response(500))
    (demo / "warn.html").write_text("<html><head><title>T</title></head><p>lorem ipsum</p></html>")
    assert "anyway" in sm.publish("warn", allow_warnings=False)


def test_netlify_error_is_reported(tmp_path):
    sm, demo = make(tmp_path, handler=lambda r: httpx.Response(401, text="bad token"))
    (demo / "good.html").write_text(GOOD)
    out = sm.publish("good")
    assert "401" in out and sm.get_deployment("good") is None


def test_api_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_BEARER_TOKEN", "t")
    monkeypatch.setenv("ARGUS_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.chdir(tmp_path)
    import importlib
    import main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app)
    h = {"Authorization": "Bearer t"}
    with open(os.path.join(main.DEMO_DIR, "apitest.html"), "w") as f:
        f.write(GOOD)
    assert c.get("/api/sites").status_code == 403
    sites = c.get("/api/sites", headers=h).json()["sites"]
    assert any(s["slug"] == "apitest" for s in sites)
    assert c.get("/api/sites/apitest/check", headers=h).json()["errors"] == []
    r = c.get("/api/sites/apitest/download", headers=h)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert c.get("/api/sites/missing/download", headers=h).status_code == 404
    # chat command routes (no LLM needed)
    reply = c.post("/chat", json={"message": "check apitest"}, headers=h).json()["response"]
    assert "Pre-publish check" in reply
    main.site_manager.netlify_token = ""
    reply = c.post("/chat", json={"message": "#argus publish apitest"}, headers=h).json()["response"]
    assert "NETLIFY_AUTH_TOKEN" in reply
    os.remove(os.path.join(main.DEMO_DIR, "apitest.html"))
