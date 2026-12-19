"""
UI language: switch language + translation dictionary for the browser
(see services/i18n.py, docs/LLM-plans/i18n.md).
"""

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlmodel import Session

from database.base import get_session
from database.models import User
from services import i18n
from services.auth_service import get_optional_user

router = APIRouter(tags=["i18n"])


class LanguageUpdate(BaseModel):
    lang: str


@router.post("/api/ui-language")
async def set_ui_language(
    data: LanguageUpdate,
    response: Response,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Set the UI language: stored on the account (logged in) and as cookie
    (also applies on the login page / after logout)."""
    lang = i18n.normalize(data.lang)
    if not lang:
        raise HTTPException(400, i18n.tr("Unsupported language."))
    if user:
        user.ui_language = lang
        session.add(user)
        session.commit()
        i18n.remember_user_lang(user.id, lang)  # type: ignore[arg-type]
    response.set_cookie(i18n.LANG_COOKIE, lang, max_age=365 * 24 * 3600, samesite="lax", path="/")
    return {"lang": lang}


@router.get("/i18n/{lang}.js")
async def i18n_js(lang: str, request: Request):
    """window.I18N for static/js/i18n.js (URL carries ?v=<version> → long cache)."""
    lang = i18n.normalize(lang) or i18n.DEFAULT_LANG
    var = "window.I18N_COURSE" if request.query_params.get("course") else "window.I18N"
    body = var + " = " + json.dumps(
        {"lang": lang, "dict": i18n.js_dict(lang)}, ensure_ascii=False
    ) + ";"
    cache = "public, max-age=31536000, immutable" if request.query_params.get("v") else "no-cache"
    return Response(body, media_type="application/javascript", headers={"Cache-Control": cache})
