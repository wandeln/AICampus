"""
UI translations (i18n) — see docs/LLM-plans/i18n.md.

- Source language is English: the English text itself is the key.
- One JSON dictionary per language in `i18n/<lang>.json` (key → translation).
  A value may also be a plural object ({"one": …, "other": …}); the form is
  chosen via the `n` argument. Adding a language = adding a file.
- The language of the current request lives in a ContextVar (set by the
  middleware in main.py) → `tr()` works in templates, API and services alike.
- Missing translation → English text (never breaks).
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

I18N_DIR = Path(__file__).resolve().parent.parent / "i18n"
DEFAULT_LANG = "en"
LANG_COOKIE = "lang"  # UI language of not-logged-in visitors

_dicts: dict[str, dict] = {}
_mtimes: dict[str, float] = {}
_lang: ContextVar[str] = ContextVar("ui_lang", default=DEFAULT_LANG)
_course_lang: ContextVar[Optional[str]] = ContextVar("course_lang", default=None)


def _load(lang: str) -> dict:
    """Dictionary of a language (reloaded when the file changes → no restart needed)."""
    path = I18N_DIR / f"{lang}.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _mtimes.get(lang) != mtime:
        _dicts[lang] = json.loads(path.read_text(encoding="utf-8"))
        _mtimes[lang] = mtime
    return _dicts[lang]


def languages() -> dict[str, str]:
    """Supported languages {code: native name}: English first, then by code
    (a dictionary may set "_before": "<code>" to be listed right before another)."""
    codes = sorted(p.stem for p in I18N_DIR.glob("*.json") if p.stem != DEFAULT_LANG)
    for code in list(codes):  # optional "_before": "<code>" in the dictionary (e.g. uk before ru)
        before = _load(code).get("_before")
        if before in codes:
            codes.remove(code)
            codes.insert(codes.index(before), code)
    out = {DEFAULT_LANG: "English"}
    for code in codes:
        out[code] = _load(code).get("_name", code)
    return out


def normalize(lang: Optional[str]) -> Optional[str]:
    """'de-DE' / 'DE' → 'de' if supported, else None."""
    if not lang:
        return None
    code = lang.strip().lower().replace("_", "-").split("-")[0]
    return code if code in languages() else None


def from_accept_language(header: Optional[str]) -> str:
    """Best supported language from an Accept-Language header, else English."""
    prefs = []
    for i, part in enumerate((header or "").split(",")):
        code, _sep, params = part.strip().partition(";")
        q = 1.0
        if params.strip().startswith("q="):
            try:
                q = float(params.strip()[2:])
            except ValueError:
                q = 0.0
        prefs.append((-q, i, code))
    for _q, _i, code in sorted(prefs):
        lang = normalize(code)
        if lang:
            return lang
    return DEFAULT_LANG


def set_lang(lang: str) -> None:
    _lang.set(lang)


def get_lang() -> str:
    return _lang.get()


def set_course_lang(lang: Optional[str]) -> None:
    _course_lang.set(lang)


def course_lang() -> str:
    """Language of the course the request belongs to (content labels like
    "Figure"); outside a course = UI language."""
    return _course_lang.get() or get_lang()


def tc(key: str, **kwargs) -> str:
    """Translate a COURSE CONTENT label into the course language."""
    return tr(key, lang=course_lang(), **kwargs)


# Cache course_id → language (middleware; updated when the setting changes)
_course_langs: dict[int, str] = {}


def course_language(course_id: int) -> Optional[str]:
    if course_id not in _course_langs:
        from sqlmodel import Session
        from database.base import engine
        from database.models import Course
        with Session(engine) as session:
            course = session.get(Course, course_id)
            if not course:
                return None
            _course_langs[course_id] = course.language
    return _course_langs[course_id]


def remember_course_lang(course_id: int, lang: str) -> None:
    _course_langs[course_id] = lang


# Cache (table, id) → course_id for API paths without course id (/api/student/tasks/7/…)
_course_of: dict[tuple[str, int], Optional[int]] = {}


def course_language_of(kind: str, obj_id: int) -> Optional[str]:
    """Course language for a task / script question id (kind = "task" | "question")."""
    key = (kind, obj_id)
    if key not in _course_of:
        from sqlmodel import Session
        from database.base import engine
        from database.models import ScriptQuestion, Task
        with Session(engine) as session:
            obj = session.get(Task if kind == "task" else ScriptQuestion, obj_id)
            _course_of[key] = obj.course_id if obj else None
    cid = _course_of[key]
    return course_language(cid) if cid else None


def flag(lang: str) -> str:
    """Flag emoji of a language (`_flag` in i18n/<lang>.json), "" if none."""
    return _load(lang).get("_flag", "") if lang in languages() else ""


def english_name(lang: str) -> str:
    """'de' → 'German' (for LLM instructions)."""
    return "English" if lang == DEFAULT_LANG else _load(lang).get("_name_en", lang)


def _plural_form(lang: str, n) -> str:
    # Enough for en/de; languages with more forms (ru, pl, …) → Babel (s. plan).
    return "one" if n == 1 else "other"


def N_(key: str) -> str:
    """Mark a string for translation without translating it (module-level
    constants): LABELS = {"a": N_("Overview")} … later tr(LABELS["a"])."""
    return key


def tr(key: str, lang: Optional[str] = None, **kwargs) -> str:
    """Translate `key` (English text) into the current UI language.
    Placeholders: tr("{n} of {m} points", n=3, m=5)."""
    lang = lang or get_lang()
    value = _load(lang).get(key) if lang != DEFAULT_LANG else None
    if value is None:
        value = _load(DEFAULT_LANG).get(key, key)
    if isinstance(value, dict):
        value = value.get(_plural_form(lang, kwargs.get("n")), value.get("other", key))
    if kwargs:
        try:
            value = value.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            pass
    return value


# ─── UI language of logged-in users (users.ui_language) ─────────
# Cache user_id → language: the middleware needs it on every request; the
# app runs as a single process, so a dict is enough (updated on change).
_user_langs: dict[int, str] = {}


def user_lang(user_id: int, detected: str) -> str:
    """Stored UI language of a user. Not set yet → the browser language
    (`detected`) is stored once (also needed for notifications/e-mails)."""
    if user_id in _user_langs:
        return _user_langs[user_id]
    from sqlmodel import Session
    from database.base import engine
    from database.models import User
    with Session(engine) as session:
        user = session.get(User, user_id)
        if not user:
            return detected
        lang = normalize(user.ui_language)
        if not lang:
            lang = user.ui_language = detected
            session.add(user)
            session.commit()
    _user_langs[user_id] = lang
    return lang


def lang_of_user(user_id: int) -> str:
    """UI language of ANOTHER user (recipient of a notification). Not detected
    yet (inactive since the i18n rollout) → German (existing accounts)."""
    if user_id in _user_langs:
        return _user_langs[user_id]
    from sqlmodel import Session
    from database.base import engine
    from database.models import User
    with Session(engine) as session:
        user = session.get(User, user_id)
        return normalize(user.ui_language if user else None) or "de"


def remember_user_lang(user_id: int, lang: str) -> None:
    _user_langs[user_id] = lang


def install_jinja(env) -> None:
    """Template helpers: {{ _("Save") }}, ui_lang(), ui_languages()."""
    env.globals.update(_=tr, _c=tc, ui_lang=get_lang, course_lang=course_lang,
                       ui_languages=languages, lang_flag=flag, i18n_version=version)


def js_dict(lang: str) -> dict:
    """Dictionary for the browser (window.I18N in static/js/i18n.js)."""
    d = dict(_load(DEFAULT_LANG))
    if lang != DEFAULT_LANG:
        d.update(_load(lang))
    return {k: v for k, v in d.items() if not k.startswith("_")}


def version(lang: str) -> str:
    """Cache-busting token for /i18n/<lang>.js."""
    _load(lang)
    _load(DEFAULT_LANG)
    return f"{int(_mtimes.get(lang, 0))}{int(_mtimes.get(DEFAULT_LANG, 0))}"
