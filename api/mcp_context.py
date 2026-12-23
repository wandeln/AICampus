"""
MCP client context: the user's browser reports its current
UI state (open page, selected text, current chapter/slide) —
the MCP tool `get_user_focus` (api/mcp_server.py) uses it.

- POST /api/mcp/client-context → upsert (session auth, own state only)

Last-write-wins: with several tabs, the most recently active one counts
(hidden tabs do not report — see static/js/mcp-context.js).
Only non-sensitive UI state; the content is not logged
(see docs/LLM-plans/mcp-client-context.md).
"""

import logging
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlmodel import Session

from database.base import get_session
from database.models import McpClientContext, User
from services.auth_service import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp", tags=["MCP"])


class ClientContextIn(BaseModel):
    url: str = Field(max_length=500)
    selection: str | None = Field(default=None, max_length=1000)
    selection_context: str | None = Field(default=None, max_length=2000)
    selection_offset: int | None = Field(default=None, ge=0, le=2000)
    section_id: int | None = Field(default=None, ge=1)
    slide: dict | None = None  # {"index": int, "count": int, "text": str}


def _clean(text: str | None, limit: int) -> str | None:
    return (text or "").strip()[:limit] or None


def to_row(user_id: int, data: ClientContextIn, row: McpClientContext | None = None) -> McpClientContext:
    """Validated UI state → McpClientContext (existing row or new, not saved)."""
    slide = data.slide or {}
    index, count = slide.get("index"), slide.get("count")
    text = slide.get("text")
    row = row or McpClientContext(user_id=user_id, url="/")
    row.url = (data.url or "").strip()[:500] or "/"
    row.selection = _clean(data.selection, 1000)
    row.selection_context = _clean(data.selection_context, 2000)
    row.selection_offset = data.selection_offset
    row.section_id = data.section_id
    row.slide_index = index if type(index) is int and index >= 0 else None
    row.slide_count = count if type(count) is int and count > 0 else None
    row.slide_text = _clean(text if isinstance(text, str) else None, 2000)
    row.updated_at = datetime.now()
    return row


@router.post("/client-context")
async def report_client_context(
    data: ClientContextIn,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Update the user's current UI state (for MCP get_user_focus)."""
    session.add(to_row(user.id, data, session.get(McpClientContext, user.id)))
    session.commit()
    return {"ok": True}
