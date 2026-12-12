"""Applet-Aufgaben (task_type=applet): Das Applet bewertet selbst.

Die Aufgabe verweist auf ein HTML-Applet-Medium des Kurses (``applet_src``,
z. B. ``/media/3/<uuid>.html#level=2`` — der Hash sind Parameter fürs
Applet). Das Applet meldet beim Einreichen ``points`` (0…max_points),
``feedback`` (Markdown); der Host hängt den aktuellen ``state`` (JSON, siehe
AppletState / AICampus.saveState) an — für die Review-Ansicht der Abgabe.
Bewertet wird im Browser → fälschbar (Übungscharakter).
"""
import json
import re
from datetime import datetime
from typing import Any, Optional

from sqlmodel import Session, select

from database.models import AppletState, CourseMedia

MAX_FEEDBACK_CHARS = 5000
MAX_STATE_BYTES = 200_000

_SRC_RE = re.compile(r"^/media/(\d+)/([A-Za-z0-9._\-]+\.html?)(#[^\s\"'<>]*)?$", re.IGNORECASE)


class AppletTaskError(ValueError):
    pass


def normalize_applet_src(session: Session, course_id: int, raw: Any) -> Optional[str]:
    """Prüft ``applet_src`` (leer → None). Muss ein HTML-Applet DIESES Kurses sein."""
    src = str(raw or "").strip()
    if not src:
        return None
    m = _SRC_RE.match(src)
    if not m or int(m.group(1)) != course_id:
        raise AppletTaskError(
            "applet_src muss ein HTML-Applet dieses Kurses sein, z. B. "
            f"/media/{course_id}/<datei>.html (optional mit #parameter).")
    media = session.exec(
        select(CourseMedia).where(CourseMedia.file_path == f"course_{course_id}/{m.group(2)}")
    ).first()
    if not media or media.media_type != "applet" or media.deleted_at is not None:
        raise AppletTaskError(f"Applet {m.group(2)} nicht gefunden.")
    return src


def grade(payload: Any, max_points: int) -> tuple[float, dict]:
    """Applet-Einreichung prüfen → (Punkte, Ergebnis-Dict für applet_result)."""
    if not isinstance(payload, dict):
        raise AppletTaskError("Ungültige Applet-Einreichung.")
    try:
        points = float(payload.get("points"))
    except (TypeError, ValueError):
        raise AppletTaskError("points muss eine Zahl sein.")
    if not 0 <= points <= max_points:
        raise AppletTaskError(f"points muss zwischen 0 und {max_points} liegen.")
    feedback = payload.get("feedback") or ""
    if not isinstance(feedback, str):
        raise AppletTaskError("feedback muss ein Text sein.")
    state = payload.get("state")
    if len(json.dumps(state)) > MAX_STATE_BYTES:
        raise AppletTaskError("Der Applet-Zustand (state) ist zu groß.")
    points = round(points, 1)
    return points, {"points": points, "feedback": feedback[:MAX_FEEDBACK_CHARS], "state": state}


def parse_result(raw: Optional[str]) -> Optional[dict]:
    try:
        res = json.loads(raw) if raw else None
    except ValueError:
        return None
    return res if isinstance(res, dict) else None


# ─── Applet-State pro User (AICampus.loadState / saveState) ──────────

def find_applet(session: Session, course_id: int, fname: str) -> Optional[CourseMedia]:
    media = session.exec(
        select(CourseMedia).where(CourseMedia.file_path == f"course_{course_id}/{fname}")
    ).first()
    if not media or media.media_type != "applet" or media.deleted_at is not None:
        return None
    return media


def _state_row(session: Session, user_id: int, media_id: int, ctx: str) -> Optional[AppletState]:
    return session.exec(
        select(AppletState)
        .where(AppletState.user_id == user_id)
        .where(AppletState.media_id == media_id)
        .where(AppletState.ctx == ctx)
    ).first()


def load_state(session: Session, user_id: int, media_id: int, ctx: str) -> Any:
    row = _state_row(session, user_id, media_id, ctx)
    try:
        return json.loads(row.state) if row else None
    except ValueError:
        return None


def save_state(session: Session, user_id: int, media_id: int, ctx: str, state: Any) -> None:
    """State speichern (None → Eintrag löschen)."""
    raw = json.dumps(state, ensure_ascii=False)
    if len(raw) > MAX_STATE_BYTES:
        raise AppletTaskError("Der Applet-Zustand (state) ist zu groß.")
    row = _state_row(session, user_id, media_id, ctx)
    if state is None:
        if row:
            session.delete(row)
    elif row:
        row.state = raw
        row.updated_at = datetime.now()
        session.add(row)
    else:
        session.add(AppletState(user_id=user_id, media_id=media_id, ctx=ctx, state=raw))
    session.commit()
