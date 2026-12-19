"""
HTML-Export (ZIP) für Skript-Kapitel / ganzes Skript / Slide-Decks.

Der Browser schickt einen fertig gerenderten DOM-Snapshot (komplettes
HTML-Dokument). Hier werden alle Verweise auf `/static/...` und
`/media/{course_id}/...` eingesammelt, als Dateien ins ZIP gelegt und auf
relative Pfade umgeschrieben → `index.html` lässt sich offline (file://)
öffnen. Rekursiv: CSS (url(...), z. B. KaTeX-Fonts) und HTML-/SVG-Applets
(eingebundene /static/vendor-Libs) werden genauso behandelt.

Siehe docs/LLM-plans/html-export.md.
"""

import base64
import json
import mimetypes
import posixpath
import re
import tempfile
import zipfile
from pathlib import Path

from sqlmodel import Session, select

from config import BASE_DIR
from database.models import CourseMedia
from services import i18n, media_service

STATIC_DIR = (BASE_DIR / "static").resolve()

# Absolute Asset-Verweise in HTML/CSS: vor dem Pfad steht ein Anführungszeichen,
# „(“ (url(...)) oder &quot; (url() im style-Attribut). ?v=…-Cache-Buster fällt weg.
_ABS_RE = re.compile(
    r"""(["'(]|&quot;)\s*(/(?:static|media)/[^"'()\s<>?#&]+)(?:\?[^"'()\s<>#&]*)?"""
)
# Relative url(...) in CSS-Dateien (z. B. katex.min.css → fonts/KaTeX_….woff2)
_CSS_REL_RE = re.compile(r"""url\(\s*['"]?(?!data:|https?:|/|#)([^'")?#\s]+)""")
# url(...) in CSS-Custom-Properties (z. B. --slides-logo): relative URLs löst der
# Browser relativ zum NUTZENDEN Stylesheet auf (static/css/slides.css) → als
# data:-URL einbetten (ortsunabhängig).
_VAR_URL_RE = re.compile(
    r"""(--[\w-]+\s*:[^;{}"]*?url\(\s*(?:["']|&quot;)?)(/(?:static|media)/[^"'()\s<>?#&]+)(?:\?[^"'()\s<>#&]*)?"""
)
_MEDIA_RE = re.compile(r"/media/(\d+)/([A-Za-z0-9._\-]+)\Z")

_TEXT_EXT = {".css", ".html", ".htm", ".svg", ".js", ".json"}
_MAX_FILES = 2000


class _Packer:
    def __init__(self, session: Session, course_id: int):
        self.session = session
        self.course_id = course_id
        self.files: dict[str, Path | bytes] = {}  # ZIP-Pfad → Quelle

    def _source(self, url: str) -> tuple[str, Path] | None:
        """Absolute URL → (ZIP-Pfad, Datei) oder None (nicht erlaubt/fehlt)."""
        if url.startswith("/static/"):
            p = (STATIC_DIR / url[len("/static/"):]).resolve()
            if p.is_relative_to(STATIC_DIR) and p.is_file():
                return "static/" + p.relative_to(STATIC_DIR).as_posix(), p
            return None
        m = _MEDIA_RE.match(url)
        if not m or int(m.group(1)) != self.course_id:
            return None  # fremder Kurs → bleibt (online) unverändert
        fname = m.group(2)
        exists = self.session.exec(
            select(CourseMedia.id).where(CourseMedia.file_path == f"course_{self.course_id}/{fname}")
        ).first()
        p = media_service.resolve_media_path(self.course_id, fname) if exists else None
        return ("media/" + fname, p) if p else None

    def _add(self, zpath: str, path: Path) -> None:
        if zpath in self.files or len(self.files) >= _MAX_FILES:
            return
        self.files[zpath] = path  # erst eintragen (Zyklen), dann ggf. umschreiben
        if path.suffix.lower() in _TEXT_EXT - {".js", ".json"}:
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.suffix.lower() == ".css":
                text = self._css_relative(zpath, text)
            self.files[zpath] = self.rewrite(text, zpath).encode("utf-8")

    def _css_relative(self, zpath: str, text: str) -> str:
        """Relative url(...) einer CSS-Datei mitkopieren (Pfade bleiben gleich)."""
        if not zpath.startswith("static/"):
            return text
        base = posixpath.dirname(zpath)
        for rel in set(_CSS_REL_RE.findall(text)):
            target = posixpath.normpath(posixpath.join(base, rel))
            src = self._source("/" + target)
            if src:
                self._add(*src)
        return text

    def _inline_var_urls(self, text: str) -> str:
        def repl(m: re.Match) -> str:
            src = self._source(m.group(2))
            if not src:
                return m.group(0)
            mime = mimetypes.guess_type(src[1].name)[0] or "application/octet-stream"
            return m.group(1) + f"data:{mime};base64," + base64.b64encode(src[1].read_bytes()).decode()

        return _VAR_URL_RE.sub(repl, text)

    def rewrite(self, text: str, from_zpath: str) -> str:
        """Absolute Asset-URLs → relativ zu from_zpath; Dateien einsammeln."""
        text = self._inline_var_urls(text)
        start = posixpath.dirname(from_zpath) or "."

        def repl(m: re.Match) -> str:
            src = self._source(m.group(2))
            if not src:
                return m.group(0)
            self._add(*src)
            return m.group(1) + posixpath.relpath(src[0], start)

        return _ABS_RE.sub(repl, text)


_I18N_SCRIPT_RE = re.compile(r'<script src="/i18n/([a-z]{2,3})\.js([^"]*)"></script>')


def _inline_i18n(html: str) -> str:
    """UI dictionary (/i18n/<lang>.js) inline → works offline (file://)."""
    def repl(m: re.Match) -> str:
        data = {"lang": m.group(1), "dict": i18n.js_dict(m.group(1))}
        var = "window.I18N_COURSE" if "course=1" in m.group(2) else "window.I18N"
        return "<script>" + var + " = " + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + ";</script>"
    return _I18N_SCRIPT_RE.sub(repl, html)


def build_zip(session: Session, course_id: int, html: str, extra: dict[str, str] | None = None):
    """index.html + Assets als ZIP (SpooledTemporaryFile, auf Position 0)."""
    packer = _Packer(session, course_id)
    index = packer.rewrite(_inline_i18n(html), "index.html")
    out = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.html", index)
        for name, content in (extra or {}).items():
            zf.writestr(name, content)
        for zpath, src in packer.files.items():
            if isinstance(src, bytes):
                zf.writestr(zpath, src)
            else:
                # Bilder/Videos sind schon komprimiert → nur speichern
                zf.write(src, zpath, compress_type=zipfile.ZIP_STORED)
    out.seek(0)
    return out
