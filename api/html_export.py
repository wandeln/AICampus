"""
HTML-Export (ZIP): POST /api/courses/{course_id}/html-export

Body: {"html": "<!doctype html>…", "filename": "Kurs - 3 - Titel"}
→ ZIP (index.html + static/ + media/). Logik: services/html_export_service.py
"""

import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlmodel import Session

from database.base import get_session
from database.models import CourseRole, User
from services.auth_service import require_course_access
from services import html_export_service
from services.i18n import tr

router = APIRouter(prefix="/api", tags=["HTML-Export"])

_MAX_HTML = 20 * 1024 * 1024


@router.post("/courses/{course_id}/html-export")
async def html_export(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(
        require_course_access(CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)
    ),
):
    body = await request.json()
    html = body.get("html")
    if not isinstance(html, str) or not html or len(html) > _MAX_HTML:
        raise HTTPException(400, tr("Invalid export content."))
    extra = body.get("files") or {}
    if not isinstance(extra, dict) or not all(
        isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_\-]+\.(js|json)", k) and isinstance(v, str)
        for k, v in extra.items()
    ):
        raise HTTPException(400, tr("Invalid additional files."))
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(body.get("filename") or "export")).strip()[:150] or "export"

    out = html_export_service.build_zip(session, course_id, html, extra)
    return StreamingResponse(
        out,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name + '.zip')}"},
    )
