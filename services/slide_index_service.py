"""
Slide index + notes persistence (pen/whiteboard).

Notes are attached to a stable ``slide_uid`` instead of the slide index. The
mapping slide→uid is maintained by the server per deck (``SlideIndex``) and reconciled
via content hashes of the leaf slides (no ``id:`` in the Markdown):

  moved → notes move along · copied → notes are cloned ·
  inserted/deleted → others untouched · edited → notes are dropped
  (but remain as orphans for ≤ 30 days and come back when the same
  content reappears: edit undo / version restore).

Reconciliation runs lazily (``get_slide_uids``) on every access, no matter
via which storage path (autosave, MCP, LLM, import, restore) the content arrived.

See docs/LLM-plans/slide-annotations-live-share.md.
"""

import difflib
import hashlib
import json
import re
import secrets
import threading
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import Session, delete, select

from database.models import (
    CourseMaterial,
    SlideAnnotation,
    SlideAnnotationShare,
    SlideIndex,
)
from services.i18n import N_
from services.slides_service import _DIRECTIVE, _split_slides, _split_vertical

ORPHAN_DAYS = 30
WB_UID = "_wb"  # pseudo slide of the global whiteboard: mode 1, f = page number (0-based)
MAX_EVENTS_PER_OP = 600
MAX_EVENTS_PER_ROW = 20000
EVENT_TYPES = {"draw", "erase", "strokeend", "clear"}
UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

_locks: dict[int, threading.Lock] = defaultdict(threading.Lock)


# ─── Hashing ────────────────────────────────────────────────────────

def leaf_hashes(content: str) -> list[str]:
    """Content hash per leaf slide in Reveal order (``--`` individually).

    Fault tolerant (lenient splitter, no strict parse_slides). Without
    ``notes:``/``transition:`` and whitespace-normalized — neither changes
    what was drawn."""
    if not content or not content.strip():
        return []
    out: list[str] = []
    for block in _split_slides(content):
        for seg in _split_vertical(block):
            lines = seg.splitlines()
            n = len(lines)
            i = 0
            while i < n and not lines[i].strip():
                i += 1
            kept: list[str] = []
            while i < n:
                m = _DIRECTIVE.match(lines[i])
                if not m:
                    break
                if m.group(1) not in ("notes", "transition"):
                    kept.append(f"{m.group(1)}: {m.group(2).strip()}")
                i += 1
            kept.extend(l.rstrip() for l in lines[i:])
            text = "\n".join(kept).strip()
            out.append(hashlib.sha1(text.encode("utf-8")).hexdigest())
    return out


def _new_uid() -> str:
    return secrets.token_urlsafe(6).replace("_", "x").replace("-", "y")[:8]


# ─── Reconciliation (pure, no DB — testable) ─────────────────────────────

def reconcile(old_uids: list[str], old_hashes: list[str], new_hashes: list[str],
              orphans: list[dict]) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    """Assigns uids to new slides.

    Returns: (new_uids, clones[(src_uid, new_uid)], dropped[(uid, hash)], revived[uid])
    ``dropped`` = old slides without a counterpart (become orphans if applicable); ``revived`` =
    orphan uids that were reassigned."""
    n = len(new_hashes)
    new_uids: list[Optional[str]] = [None] * n
    used_old: set[int] = set()

    # 1) same blocks (covers insert/delete; identical slides pair up position-faithfully)
    sm = difflib.SequenceMatcher(None, old_hashes, new_hashes, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                new_uids[j1 + k] = old_uids[i1 + k]
                used_old.add(i1 + k)

    # 2) moved: remaining new slide == remaining old slide
    pool: dict[str, deque] = defaultdict(deque)
    for i, h in enumerate(old_hashes):
        if i not in used_old:
            pool[h].append(i)
    for j in range(n):
        if new_uids[j] is None and pool.get(new_hashes[j]):
            i = pool[new_hashes[j]].popleft()
            new_uids[j] = old_uids[i]
            used_old.add(i)

    # 3) copied / revived / new (in order so that copies of copies work)
    orphan_pool: dict[str, deque] = defaultdict(deque)
    for o in orphans:
        orphan_pool[o["hash"]].append(o["uid"])
    clones: list[tuple[str, str]] = []
    revived: list[str] = []
    for j in range(n):
        if new_uids[j] is not None:
            continue
        h = new_hashes[j]
        src = next((new_uids[k] for k in range(j - 1, -1, -1) if new_hashes[k] == h and new_uids[k]), None)
        if src is None:
            src = next((new_uids[k] for k in range(j + 1, n) if new_hashes[k] == h and new_uids[k]), None)
        if src is not None:
            nu = _new_uid()
            clones.append((src, nu))
            new_uids[j] = nu
        elif orphan_pool.get(h):
            nu = orphan_pool[h].popleft()
            revived.append(nu)
            new_uids[j] = nu
        else:
            new_uids[j] = _new_uid()

    dropped = [(old_uids[i], old_hashes[i]) for i in range(len(old_uids)) if i not in used_old]
    return [u for u in new_uids if u is not None], clones, dropped, revived


# ─── Index (DB) ─────────────────────────────────────────────────────

def get_slide_uids(session: Session, deck: CourseMaterial) -> list[str]:
    """uids of the deck's leaf slides (same order as Reveal);
    reconciles the index first if the content changed."""
    new_hashes = leaf_hashes(deck.content)
    idx = session.get(SlideIndex, deck.id)
    if idx is not None and idx.hashes == new_hashes:
        return list(idx.uids)

    with _locks[deck.id]:
        idx = session.get(SlideIndex, deck.id, populate_existing=True)
        if idx is not None and idx.hashes == new_hashes:
            return list(idx.uids)
        now = datetime.now()
        if idx is None:
            idx = SlideIndex(deck_id=deck.id, uids=[], hashes=[], orphans=[])
        new_uids, clones, dropped, revived = reconcile(idx.uids, idx.hashes, new_hashes, idx.orphans)

        # copies: clone the source's rows
        for src, dst in clones:
            for row in session.exec(select(SlideAnnotation).where(
                    SlideAnnotation.deck_id == deck.id, SlideAnnotation.slide_uid == src)).all():
                session.add(SlideAnnotation(
                    deck_id=deck.id, mode=row.mode, slide_uid=dst, f=row.f,
                    events=json.loads(json.dumps(row.events)), rev=1, updated_at=now))

        # orphans: existing (without revived, without expired) + newly orphaned
        cutoff = now - timedelta(days=ORPHAN_DAYS)
        keep: list[dict] = []
        expired: list[str] = []
        for o in idx.orphans:
            if o["uid"] in revived:
                continue
            if datetime.fromisoformat(o["at"]) < cutoff:
                expired.append(o["uid"])
            else:
                keep.append(o)
        live = set(new_uids)
        for uid, h in dropped:
            if uid in live:
                continue
            has_rows = session.exec(select(SlideAnnotation.id).where(
                SlideAnnotation.deck_id == deck.id, SlideAnnotation.slide_uid == uid)).first()
            if has_rows is not None:
                keep.append({"uid": uid, "hash": h, "at": now.isoformat()})
        if expired:
            session.exec(delete(SlideAnnotation).where(
                SlideAnnotation.deck_id == deck.id, SlideAnnotation.slide_uid.in_(expired)))  # type: ignore[attr-defined]

        idx.uids = new_uids
        idx.hashes = new_hashes
        idx.orphans = keep
        session.add(idx)
        session.commit()
        return list(new_uids)


# ─── Release ───────────────────────────────────────────────────────

def is_shared(session: Session, deck_id: int) -> bool:
    row = session.get(SlideAnnotationShare, deck_id)
    return bool(row and row.shared)


def set_shared(session: Session, deck_id: int, shared: bool, user_id: Optional[int]) -> None:
    row = session.get(SlideAnnotationShare, deck_id) or SlideAnnotationShare(deck_id=deck_id)
    row.shared = shared
    row.updated_at = datetime.now()
    row.updated_by = user_id
    session.add(row)
    session.commit()


# ─── Load / change notes ─────────────────────────────────────────

def row_dict(r: SlideAnnotation) -> dict:
    return {"uid": r.slide_uid, "mode": r.mode, "f": r.f, "rev": r.rev, "events": r.events}


def load_all(session: Session, deck: CourseMaterial) -> list[dict]:
    """All rows of the currently existing slides + the global whiteboard (orphans excluded)."""
    uids = get_slide_uids(session, deck) + [WB_UID]
    rows = session.exec(select(SlideAnnotation).where(
        SlideAnnotation.deck_id == deck.id, SlideAnnotation.slide_uid.in_(uids))).all()  # type: ignore[attr-defined]
    return [row_dict(r) for r in rows]


def load_slide(session: Session, deck_id: int, uid: str) -> list[dict]:
    rows = session.exec(select(SlideAnnotation).where(
        SlideAnnotation.deck_id == deck_id, SlideAnnotation.slide_uid == uid)).all()
    return [row_dict(r) for r in rows]


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e7


def clean_event(e) -> Optional[dict]:
    """Whitelist + type check of a chalkboard event (the server does not trust the client)."""
    if not isinstance(e, dict) or e.get("type") not in EVENT_TYPES:
        return None
    t = e["type"]
    out: dict = {"type": t}
    if t == "draw":
        if not all(_num(e.get(k)) for k in ("x1", "y1", "x2", "y2")) or not isinstance(e.get("color"), int):
            return None
        out.update({k: e[k] for k in ("x1", "y1", "x2", "y2", "color")})
    elif t == "erase":
        if not (_num(e.get("x")) and _num(e.get("y"))):
            return None
        out.update({"x": e["x"], "y": e["y"]})
    if isinstance(e.get("board"), int) and 0 <= e["board"] < 1000:
        out["board"] = e["board"]
    sid = e.get("sid")
    if isinstance(sid, str) and len(sid) <= 40:
        out["sid"] = sid
    if _num(e.get("time")):
        out["time"] = e["time"]
    return out


def _last_group(events: list) -> Optional[str]:
    """sid of the last COMPLETED group (strokeend/clear) — a stroke currently in progress
    by another lecturer is thus not removed mid-drawing."""
    for e in reversed(events):
        if e.get("type") in ("strokeend", "clear") and e.get("sid"):
            return e["sid"]
    return events[-1].get("sid") if events else None


def _what(group: list) -> str:
    """Kind of a group for the hint "… undone by X" — English i18n key
    (sent out via WebSocket, the client translates with _())."""
    types = {e.get("type") for e in group}
    return N_("Drawing") if "draw" in types else N_("Erasure") if "erase" in types else N_("Deletion")


def apply_op(session: Session, deck_id: int, op: dict, redo: dict) -> Optional[dict]:
    """Applies a client op and persists it.

    kind: append (events) | undo | redo | reset_all. Undo/redo form ONE shared
    history per row (slide/fragment/whiteboard page) for all lecturers; ``redo`` is
    the room's ephemeral redo buffer ({(uid, mode, f): [groups]}), every append clears it.
    Returns: sanitized op incl. ``rev`` (without rev for reset_all; undo → kind "remove",
    redo → kind "append") or None for an invalid op / nothing to do.
    Caller serializes per deck (asyncio.Lock)."""
    kind = op.get("kind")
    if kind == "reset_all":
        session.exec(delete(SlideAnnotation).where(SlideAnnotation.deck_id == deck_id))
        session.commit()
        redo.clear()
        return {"kind": "reset_all"}

    uid, mode, f = op.get("slide"), op.get("mode"), op.get("f", -1)
    if not (isinstance(uid, str) and UID_RE.match(uid) and mode in (0, 1)
            and isinstance(f, int) and -1 <= f < 1000):
        return None
    row = session.exec(select(SlideAnnotation).where(
        SlideAnnotation.deck_id == deck_id, SlideAnnotation.mode == mode,
        SlideAnnotation.slide_uid == uid, SlideAnnotation.f == f)).first()
    key = (uid, mode, f)

    if kind == "append":
        raw = op.get("events")
        if not isinstance(raw, list) or not raw or len(raw) > MAX_EVENTS_PER_OP:
            return None
        events = [ev for ev in (clean_event(e) for e in raw) if ev]
        if not events:
            return None
        if row is None:
            row = SlideAnnotation(deck_id=deck_id, mode=mode, slide_uid=uid, f=f, events=[], rev=0)
        if len(row.events) + len(events) > MAX_EVENTS_PER_ROW:
            return None
        row.events = list(row.events) + events
        redo.pop(key, None)                       # new strokes → redo expires
        out_kind, out_extra = "append", {"events": events}
    elif kind == "undo":
        sid = _last_group(row.events) if row else None
        if sid is None:
            return None
        gone = [e for e in row.events if e.get("sid") == sid]
        row.events = [e for e in row.events if e.get("sid") != sid]
        stack = redo.setdefault(key, [])
        stack.append(gone)
        del stack[:-100]
        out_kind, out_extra = "remove", {"sids": [sid], "what": _what(gone)}
    elif kind == "redo":
        stack = redo.get(key)
        if row is None or not stack:
            return None
        gone = stack.pop()
        row.events = list(row.events) + gone
        out_kind, out_extra = "append", {"events": gone, "what": _what(gone)}
    else:
        return None

    row.rev += 1
    row.updated_at = datetime.now()
    session.add(row)
    session.commit()
    return {"kind": out_kind, "slide": uid, "mode": mode, "f": f, "rev": row.rev, **out_extra}
