"""
Copyright 2024-2026 ChatterMate

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

"""Tests for the widget diagnostic endpoint (POST /api/v1/debug/widget-test).

Token gating (404, never 401), unknown widget (404), bad body (422), the
no-AI-config trace, and a happy-path trace shape check against the stub
hosted provider (tests/stub_provider.py) — the same stub the lean
streaming tests use, so the turn runs the real widget path
(build_widget_agent + ChatAgent.stream_response) with no live model and
no charges.
"""

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import widget_debug
from app.database import get_db
from app.models.ai_config import AIModelType
from app.models.chat_history import ChatHistory
from app.models.customer import Customer
from app.models.session_to_agent import SessionToAgent
from tests.stub_provider import StubProviderServer

test_app = FastAPI()
test_app.include_router(widget_debug.router, prefix="/api/v1/debug")

TOKEN = "debug-test-token"


@pytest.fixture
def client(db):
    def _override_db():
        yield db

    test_app.dependency_overrides[get_db] = _override_db
    with TestClient(test_app) as c:
        yield c
    test_app.dependency_overrides.clear()


@pytest.fixture
def debug_token(monkeypatch):
    monkeypatch.setenv("DEBUG_TOKEN", TOKEN)
    return TOKEN


@pytest.fixture
def stub(monkeypatch):
    """Stub provider up for one test; localhost bypasses any proxy."""
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    server = StubProviderServer(deltas=["Hello ", "streamed ", "world"],
                                chunk_delay=0.05).start()
    yield server
    server.stop()


@pytest.fixture
def stub_ai_config(db, test_ai_config, stub):
    """Point the fixture AI config at the stub provider.

    Reuses test_ai_config's dummy key (never leaves localhost); only the
    model and base URL change, so this stays the org's only active config.
    """
    test_ai_config.model_type = AIModelType.OPENAI_COMPATIBLE
    test_ai_config.model_name = "stub-model"
    test_ai_config.settings = {"base_url": stub.base_url}
    db.commit()
    db.refresh(test_ai_config)
    return test_ai_config


def _post(client, token, widget_id, message="Hello, what services do you offer?"):
    headers = {}
    if token is not None:
        headers["X-Debug-Token"] = token
    return client.post(
        "/api/v1/debug/widget-test",
        json={"widget_id": widget_id, "message": message},
        headers=headers,
    )


# --- Token gating ------------------------------------------------------------

def test_token_missing_404(client, debug_token, test_widget):
    resp = _post(client, None, str(test_widget.id))
    assert resp.status_code == 404


def test_wrong_token_404(client, debug_token, test_widget):
    resp = _post(client, "not-the-token", str(test_widget.id))
    assert resp.status_code == 404


def test_token_unset_404(client, test_widget, monkeypatch):
    monkeypatch.delenv("DEBUG_TOKEN", raising=False)
    resp = _post(client, TOKEN, str(test_widget.id))
    assert resp.status_code == 404


# --- Resolution ---------------------------------------------------------------

def test_unknown_widget_404(client, debug_token):
    resp = _post(client, TOKEN, str(uuid.uuid4()))
    assert resp.status_code == 404


def test_bad_widget_id_404(client, debug_token):
    resp = _post(client, TOKEN, "not-a-uuid")
    assert resp.status_code == 404


def test_bad_body_422(client, debug_token, test_widget):
    resp = client.post(
        "/api/v1/debug/widget-test",
        json={"widget_id": str(test_widget.id)},
        headers={"X-Debug-Token": TOKEN},
    )
    assert resp.status_code == 422


# --- No AI config ---------------------------------------------------------------

def test_no_ai_config_returns_error_not_reply(client, debug_token, test_widget, test_agent):
    resp = _post(client, TOKEN, str(test_widget.id))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["widget"] == {"id": str(test_widget.id), "name": "Test Widget"}
    assert body["agent"] == {"id": str(test_agent.id), "name": "Test Agent"}
    assert body["org_id"] == str(test_widget.organization_id)
    assert body["instructions_len"] == len("Test instructions")
    assert body["instructions_has_ayesha"] is False
    assert body["linked_kb"] == []
    assert body["kb_gate"]["passed"] is False
    assert body["lean_eligible"] is False
    assert body["ai_reply"] is None
    assert body["error"] == "AI configuration required"
    assert isinstance(body["elapsed_ms"], int)


# --- Happy path against the stub provider --------------------------------------

def test_happy_path_trace_shape_with_stub(
    client, debug_token, test_widget, test_agent, stub_ai_config, db, monkeypatch
):
    # ChatAgent.__init__ builds agno Postgres session storage from the
    # live DATABASE_URL engine; the SQLite harness has no live Postgres.
    # The lean turn under test never touches storage (it builds its own
    # storage-less agent), so stub the class out for this test only.
    monkeypatch.setattr(
        "app.agents.chat_agent.EncryptedPostgresAgentStorage",
        lambda *args, **kwargs: MagicMock(),
    )
    resp = _post(client, TOKEN, str(test_widget.id))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Resolution
    assert body["widget"] == {"id": str(test_widget.id), "name": "Test Widget"}
    assert body["agent"] == {"id": str(test_agent.id), "name": "Test Agent"}
    assert body["org_id"] == str(test_widget.organization_id)
    # Instructions: the fixture agent's ["Test instructions"]
    assert body["instructions_len"] == len("Test instructions")
    assert body["instructions_has_ayesha"] is False
    # No knowledge linked to the fixture agent
    assert body["linked_kb"] == []
    # No KB in the test org: gate cannot pass
    assert body["kb_gate"]["top_source"] is None
    assert body["kb_gate"]["passed"] is False
    assert body["kb_gate"]["matched_keywords"] == []
    # A simple text turn takes the lean path: no tools, actions, or handover
    assert body["lean_eligible"] is True
    assert body["lean_reason"].startswith("lean:")
    # The lean prompt leads with the fixture agent's own instructions
    # (not Ayesha — the fixture agent has no such instructions), not the
    # generic identity line
    assert body["system_prompt_preview"].startswith("<<<OPERATOR INSTRUCTIONS>>>")
    assert "Test instructions" in body["system_prompt_preview"]
    assert len(body["system_prompt_preview"]) <= 600
    # One real turn through the widget's streaming path, via the stub
    assert body["ai_reply"] == "Hello streamed world"
    assert body["error"] is None
    assert isinstance(body["elapsed_ms"], int)
    assert body["elapsed_ms"] >= 0

    # The debug turn leaves nothing behind: no debug session, customer, or
    # chat rows in the inbox.
    assert db.query(SessionToAgent).count() == 0
    assert db.query(Customer).count() == 0
    assert db.query(ChatHistory).count() == 0
