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

"""Widget diagnostic endpoint: one widget + one message, full trace.

For a given widget and visitor message, shows what the AI was given and
what it replied, so a mismatch between the dashboard setup (instructions,
linked knowledge) and the live reply can be pinpointed:

- which widget / agent / org resolved (and whether the agent belongs to
  the widget's org, as the widget socket checks it),
- the agent's instructions (length + whether they name Ayesha — never the
  full text, and never any key),
- which knowledge is linked to THAT agent,
- the KB relevance-gate result for this message (top hit, confidence,
  matched keywords, pass/fail — the gate details find_kb_context swallows),
- whether this message would take the lean streaming path or the full
  agent (the lean prompt carries no operator instructions at all, which
  is why a simple question can answer as "Wetracer" while the dashboard
  instructions say "Ayesha"),
- a short preview of the system prompt the turn actually used,
- one real turn through the same path the widget socket uses
  (build_widget_agent + ChatAgent.stream_response, drained, not streamed
  to the caller).

SECURITY: the endpoint is DISABLED unless env var DEBUG_TOKEN is set and
non-empty. A missing token, or a header that does not match, returns 404
— never 401 — so the endpoint does not reveal itself. No API key,
encrypted key, or full system prompt is ever returned: the prompt preview
is capped (600 chars lean, 300 chars full — the full prompt starts with
the raw instructions), KB text inside it is bounded by the same cap, and
instructions are reported as length + has_ayesha only. The AI turn runs
on a throwaway debug session + customer that are deleted afterwards, so
no debug conversation ever lands in the inbox.
"""

import asyncio
import hmac
import os
import time
import uuid
from types import SimpleNamespace
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.agents.chat_agent import ChatAgent
from app.core.logger import get_logger
from app.database import get_db
from app.models.chat_history import ChatHistory
from app.models.customer import Customer
from app.models.guardrail_event import GuardrailEvent
from app.models.session_to_agent import SessionStatus, SessionToAgent
from app.repositories.ai_config import AIConfigRepository
from app.repositories.knowledge import KnowledgeRepository
from app.repositories.knowledge_to_agent import KnowledgeToAgentRepository
from app.repositories.widget import WidgetRepository
from app.services.kb_context import (
    MIN_CONFIDENCE,
    MIN_MATCHED_KEYWORDS,
    _confidence,
    _parse_rendered,
    _trim_context,
)
from app.services.widget_reply import build_widget_agent
from app.tools.knowledge_search_byagent import KnowledgeSearchByAgent

logger = get_logger(__name__)
router = APIRouter()

# A turn can take a while on a slow model; bound it so the request cannot
# hang forever (the live suite uses the same 120s turn budget).
TURN_TIMEOUT_SECONDS = 120
# Lean prompt preview cap. The lean prompt carries no operator
# instructions; the KB background inside it starts after ~450 chars of
# preamble, so at most ~150 chars of article text can appear — within
# the 300-char KB excerpt cap.
LEAN_PREVIEW_MAX = 600
# Full prompt preview cap. The full prompt starts with the raw operator
# instructions, which are reported as length + has_ayesha only, so the
# preview is capped tighter than the lean one.
FULL_PREVIEW_MAX = 300


def _debug_token() -> str:
    """The gate token, read per request so tests can set it via env."""
    return os.environ.get("DEBUG_TOKEN", "") or ""


def _require_debug_token(x_debug_token: Optional[str]) -> None:
    """404 unless DEBUG_TOKEN is set and the header matches it.

    404, not 401: a disabled endpoint must not reveal that it exists.
    """
    token = _debug_token()
    if not token:
        raise HTTPException(status_code=404, detail="Not found")
    if not x_debug_token or not hmac.compare_digest(x_debug_token, token):
        raise HTTPException(status_code=404, detail="Not found")


class WidgetTestRequest(BaseModel):
    widget_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1, max_length=4000)


class WidgetInfo(BaseModel):
    id: str
    name: str


class AgentInfo(BaseModel):
    id: str
    name: str


class LinkedKBItem(BaseModel):
    id: int
    source: str
    source_type: str


class KBGate(BaseModel):
    top_source: Optional[str] = None
    confidence: float = 0.0
    matched_keywords: list = []
    passed: bool = False


class WidgetTestResponse(BaseModel):
    widget: WidgetInfo
    agent: AgentInfo
    org_id: str
    instructions_len: int
    instructions_has_ayesha: bool
    linked_kb: list = []
    kb_gate: KBGate
    lean_eligible: bool
    lean_reason: str
    system_prompt_preview: str
    ai_reply: Optional[str] = None
    error: Optional[str] = None
    elapsed_ms: int


async def _probe_kb_gate(agent_id, org_id, message: str):
    """The KB relevance gate for one message, with its details kept.

    Same search and same gate functions as find_kb_context (the tool's
    search, _parse_rendered, _confidence, MIN_CONFIDENCE /
    MIN_MATCHED_KEYWORDS) — but find_kb_context returns None on a gate
    failure, which hides which article was the top hit and by how much it
    missed. Returns (gate dict, gated context string or None).
    """
    gate = KBGate()
    try:
        # UUID objects, not strings: the UUID columns' bind processor calls
        # .hex, which a str does not have (Postgres adapts str UUIDs, the
        # SQLite harness does not — and the repo types ask for UUID).
        tool = KnowledgeSearchByAgent(agent_id=agent_id, org_id=org_id)
        rendered = await asyncio.to_thread(tool.search_knowledge_base, message.strip())
        parsed = _parse_rendered(rendered)
        if parsed is None:
            return gate, None
        _source_type, name, body = parsed
        confidence, matched = _confidence(message, name, body)
        passed = confidence >= MIN_CONFIDENCE and len(matched) >= MIN_MATCHED_KEYWORDS
        gate = KBGate(
            top_source=name,
            confidence=round(confidence, 4),
            matched_keywords=matched,
            passed=passed,
        )
        return gate, (_trim_context(body) if passed else None)
    except Exception as e:
        # Search or embedding failing must not fail the trace: the turn
        # itself answers without KB context in that case.
        logger.warning(f"Widget debug KB probe failed: {e}")
        return gate, None


def _lean_reason(chat_agent: ChatAgent, message: str) -> str:
    """Why this message takes the lean or the full path.

    Mirrors ChatAgent._stream_eligible's checks in the same order (no
    images/attachments exist on a debug turn, so those two checks are
    already satisfied) and names the deciding condition. The bool itself
    always comes from the real _stream_eligible call.
    """
    lowered = (message or "").strip().lower()
    if getattr(chat_agent, "_host_action_functions", None):
        return "full: host actions must be offered (the full agent pauses the run)"
    if getattr(chat_agent, "extra_toolkits", None):
        return "full: extra toolkits present (full agent only)"
    for tool in getattr(chat_agent, "tools", None) or []:
        name = type(tool).__name__
        if name == "TicketTools":
            if any(p in lowered for p in ChatAgent._STREAM_TICKET_INTENT):
                return "full: ticket intent (the lean agent cannot create tickets)"
            continue
        return f"full: {name} tool required (full agent only)"
    if getattr(chat_agent, "lead_capture_enabled", False) and not getattr(
        chat_agent, "lead_already_captured", False
    ):
        return "full: lead capture pending"
    if lowered in ("goodbye", "bye", "good bye", "that's all", "that is all"):
        return "full: goodbye (structured end_chat)"
    for phrase in ChatAgent._STREAM_BLOCKLIST:
        if phrase in lowered:
            return f"full: asks for a human ({phrase!r})"
    return "lean: simple text turn — no tools, actions, ticket intent, or handover request"


def _full_system_prompt(chat_agent: ChatAgent) -> str:
    """The full agent's system message, if the built agent exposes it."""
    raw = getattr(getattr(chat_agent, "agent", None), "instructions", None)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (list, tuple)):
        return "\n".join(str(x) for x in raw)
    return ""


_DEBUG_DELETE_STMTS = [
    # Child rows first, keyed only on this debug session/customer, so
    # nothing pre-existing is touched (mirrors tests_live/conftest.py).
    "delete from tickets where id in "
    "(select ticket_id from ticket_sessions where session_id = :s)",
    "delete from ticket_sessions where session_id = :s",
    "delete from lead_capture_responses where session_id = :s",
    "delete from ratings where session_id = :s",
    "delete from chat_history where session_id = :s",
    "delete from guardrail_events where session_id = :s",
    "delete from session_to_agents where session_id = :s",
    "delete from tickets where customer_id = :c",
    "delete from lead_capture_responses where customer_id = :c",
    "delete from customers where id = :c",
]


def _delete_debug_rows(db: Session, session_id: uuid.UUID, customer_id: uuid.UUID) -> None:
    """Remove everything the debug turn created.

    ORM deletes for the rows a turn actually creates: the UUID bind
    processor stores UUIDs as 32-char hex on SQLite, so a raw-SQL delete
    with the hyphenated str form matches nothing there. ORM filters bind
    the UUID objects and match on both backends. The ticket/lead/rating
    deletes stay raw SQL: a debug turn never creates those rows, and on
    Postgres the text form works (mirrors tests_live/conftest.py).
    """
    try:
        db.query(ChatHistory).filter(ChatHistory.session_id == session_id).delete()
        db.query(GuardrailEvent).filter(GuardrailEvent.session_id == session_id).delete()
        db.query(SessionToAgent).filter(SessionToAgent.session_id == session_id).delete()
        db.query(Customer).filter(Customer.id == customer_id).delete()
        db.commit()
    except Exception:
        db.rollback()
    for stmt in _DEBUG_DELETE_STMTS:
        try:
            db.execute(text(stmt), {"s": str(session_id), "c": str(customer_id)})
            db.commit()
        except Exception:
            db.rollback()


@router.post("/widget-test", response_model=WidgetTestResponse)
async def widget_test(
    body: WidgetTestRequest,
    x_debug_token: Optional[str] = Header(default=None, alias="X-Debug-Token"),
    db: Session = Depends(get_db),
):
    started = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    _require_debug_token(x_debug_token)

    try:
        widget_uuid = uuid.UUID(body.widget_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail="Widget not found")

    # Resolve widget -> agent -> org exactly as the widget socket does:
    # a widget whose agent is not its own organization's serves nothing.
    widget_repo = WidgetRepository(db)
    widget = widget_repo.get_widget(str(widget_uuid))
    agent = widget_repo.get_widget_agent(widget) if widget else None
    if widget is None or agent is None:
        raise HTTPException(status_code=404, detail="Widget not found")
    org_id = widget.organization_id

    ai_config = AIConfigRepository(db).get_active_config(org_id)

    # Instructions: length + Ayesha check only, never the full text.
    instructions = "\n".join(agent.instructions or [])
    instructions_len = len(instructions)
    instructions_has_ayesha = "ayesha" in instructions.lower()

    # Knowledge linked to THIS agent (not merely indexed for the org).
    linked_kb: list = []
    knowledge_repo = KnowledgeRepository(db)
    for link in KnowledgeToAgentRepository(db).get_by_agent(agent.id):
        kb = knowledge_repo.get_by_id(link.knowledge_id)
        if kb is None:
            continue
        source_type = getattr(kb.source_type, "value", None) or str(kb.source_type)
        linked_kb.append(
            LinkedKBItem(id=kb.id, source=kb.source, source_type=source_type)
        )

    # KB relevance gate for this message (details kept, unlike find_kb_context).
    kb_gate, kb_context = await _probe_kb_gate(agent.id, org_id, body.message)

    base = {
        "widget": WidgetInfo(id=str(widget.id), name=widget.name),
        "agent": AgentInfo(id=str(agent.id), name=agent.name),
        "org_id": str(org_id),
        "instructions_len": instructions_len,
        "instructions_has_ayesha": instructions_has_ayesha,
        "linked_kb": linked_kb,
        "kb_gate": kb_gate,
    }

    if ai_config is None:
        # Same refusal as the widget socket (ai_config_missing): no turn
        # can run, so there is no lean/full decision and no reply.
        return WidgetTestResponse(
            **base,
            lean_eligible=False,
            lean_reason="no AI config: the widget refuses the connection (ai_config_missing)",
            system_prompt_preview="",
            ai_reply=None,
            error="AI configuration required",
            elapsed_ms=elapsed(),
        )

    # One real turn on a throwaway debug session, via the same path the
    # widget socket uses (build_widget_agent + stream_response, drained).
    session_id = uuid.uuid4()
    customer_id = uuid.uuid4()
    db.add(
        Customer(
            id=customer_id,
            organization_id=org_id,
            email=f"debug-{session_id.hex[:12]}@example.com",
            full_name="Debug Visitor",
        )
    )
    db.add(
        SessionToAgent(
            session_id=session_id,
            organization_id=org_id,
            customer_id=customer_id,
            agent_id=agent.id,
            status=SessionStatus.OPEN,
        )
    )
    db.commit()

    chat_agent = None
    ai_reply: Optional[str] = None
    error: Optional[str] = None
    lean_eligible = False
    lean_reason = "turn not run"
    system_prompt_preview = ""
    try:
        session = {
            "org_id": str(org_id),
            "agent_id": str(agent.id),
            "customer_id": str(customer_id),
            "session_id": str(session_id),
            # Same snapshot the socket stores: encrypted key + model fields.
            # build_widget_agent decrypts the key, as the widget does.
            "ai_config": SimpleNamespace(
                encrypted_api_key=ai_config.encrypted_api_key,
                model_name=ai_config.model_name,
                model_type=ai_config.model_type,
                settings=ai_config.settings,
            ),
            "source": "debug",
        }
        chat_agent = await build_widget_agent(session)

        # The real lean/full decision, on the real agent.
        lean_eligible = bool(chat_agent._stream_eligible(body.message))
        lean_reason = _lean_reason(chat_agent, body.message)

        # The prompt the turn actually uses: lean instructions when the
        # widget would stream lean, else the full system message.
        if lean_eligible:
            system_prompt_preview = chat_agent._lean_instructions(None, kb_context)[
                :LEAN_PREVIEW_MAX
            ]
        else:
            system_prompt_preview = _full_system_prompt(chat_agent)[:FULL_PREVIEW_MAX]

        async def _drain() -> Optional[str]:
            """Consume the widget's streaming turn; return a stream error, if any."""
            async for event in chat_agent.stream_response(
                message=body.message,
                session_id=str(session_id),
                org_id=str(org_id),
                agent_id=str(agent.id),
                customer_id=str(customer_id),
            ):
                if event.get("type") == "error":
                    return str(event.get("error") or "streaming turn failed")
            return None

        try:
            stream_error = await asyncio.wait_for(_drain(), timeout=TURN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            stream_error = f"AI turn timed out after {TURN_TIMEOUT_SECONDS}s"
        response = getattr(chat_agent, "last_stream_response", None)
        if response is not None and getattr(response, "message", None):
            ai_reply = response.message
        elif getattr(chat_agent, "last_paused_turn", None) is not None:
            error = "turn paused on a host action (no reply produced)"
        elif stream_error:
            error = stream_error[:500]
        else:
            error = "turn produced no reply"
    except Exception as e:
        # Never leak a traceback: a short error string only.
        logger.exception(f"Widget debug turn failed (widget {widget.id}): {e}")
        error = f"{type(e).__name__}: {e}"[:500]
    finally:
        if chat_agent is not None:
            try:
                await chat_agent.safe_cleanup_mcp_tools()
            except Exception:
                pass
        _delete_debug_rows(db, session_id, customer_id)

    return WidgetTestResponse(
        **base,
        lean_eligible=lean_eligible,
        lean_reason=lean_reason,
        system_prompt_preview=system_prompt_preview,
        ai_reply=ai_reply,
        error=error,
        elapsed_ms=elapsed(),
    )
