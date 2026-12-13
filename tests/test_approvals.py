"""Approval-gate tests: the model can queue emails but never send them."""
import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_BEARER_TOKEN", "t")
    monkeypatch.setenv("ARGUS_DB_PATH", str(tmp_path / "app.db"))
    import main
    importlib.reload(main)
    sent = []
    monkeypatch.setattr(main, "_smtp_send", lambda r, s, b: sent.append((r, s, b)) or "sent_live")
    from fastapi.testclient import TestClient
    return main, TestClient(main.app), sent


H = {"Authorization": "Bearer t"}


def test_llm_tool_only_queues(app):
    main, c, sent = app
    out = main.execute_jarvis_tool_call("gmail_send_or_draft",
                                        {"recipient": "a@b.com", "subject": "Hi", "body": "x", "send_immediately": True})
    assert "waiting for your approval" in out and sent == []
    assert len(main.outbox_list()) == 1


def test_tool_schema_has_no_send_flag(app):
    main, _, _ = app
    decl = next(d for d in main.JARVIS_TOOL_DECLARATIONS if d["function"]["name"] == "gmail_send_or_draft")
    assert "send_immediately" not in decl["function"]["parameters"]["properties"]


def test_send_via_chat_command(app):
    main, c, sent = app
    main.execute_jarvis_tool_call("gmail_send_or_draft", {"recipient": "a@b.com", "subject": "Hi", "body": "x"})
    eid = main.outbox_list()[0]["email_id"]
    assert "a@b.com" in c.post("/chat", json={"message": "outbox"}, headers=H).json()["response"]
    assert "Sent" in c.post("/chat", json={"message": f"send {eid}"}, headers=H).json()["response"]
    assert sent == [("a@b.com", "Hi", "x")]
    assert main.outbox_list() == []
    # can't send twice
    assert "No email" in main.outbox_send(eid)


def test_discard_and_api(app):
    main, c, sent = app
    main.execute_jarvis_tool_call("gmail_send_or_draft", {"recipient": "a@b.com", "subject": "Hi", "body": "x"})
    eid = main.outbox_list()[0]["email_id"]
    assert c.get("/api/outbox").status_code == 403
    assert len(c.get("/api/outbox", headers=H).json()["pending"]) == 1
    assert "Discarded" in c.post(f"/api/outbox/{eid}/discard", headers=H).json()["message"]
    assert "No email" in main.outbox_send(eid) and sent == []


def test_failed_send_stays_pending(app, monkeypatch):
    main, c, sent = app
    monkeypatch.setattr(main, "_smtp_send", lambda r, s, b: "smtp_error (boom)")
    main.execute_jarvis_tool_call("gmail_send_or_draft", {"recipient": "a@b.com", "subject": "Hi", "body": "x"})
    eid = main.outbox_list()[0]["email_id"]
    assert "still in the outbox" in main.outbox_send(eid)
    assert len(main.outbox_list()) == 1


def test_calendar_cancel_requires_single_match(app):
    main, _, _ = app
    main.tool_calendar_add_event("Team sync", "2026-12-14 10:00", "2026-12-14 11:00")
    main.tool_calendar_add_event("Team lunch", "2026-12-15 12:00", "2026-12-15 13:00")
    out = main.tool_calendar_delete_event("team")
    assert "didn't cancel" in out
    assert "Cancelled" in main.tool_calendar_delete_event("Team lunch")
    assert "Cancelled" in main.tool_calendar_delete_event("team")  # only one left now
