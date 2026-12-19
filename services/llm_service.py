"""
LLM service: communication with OpenAI-compatible endpoints.

Supports:
- Qwen3, Llama, Mistral, etc. (any OpenAI-compatible model)
- Grading with JSON response
- Task generation (create/modify tasks, model solution, code templates)
- Config per course (URL, model, prompt)
"""

import asyncio
import inspect
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional, Any

from jinja2 import Template
from openai import AsyncOpenAI, BadRequestError
from sqlmodel import Session, select

from config import LLM_API_URL, LLM_API_KEY, LLM_MODEL, LLM_TEMPERATURE, LLM_TIMEOUT
from database.base import engine
from database.models import LLMDebugEntry, User
from services.auth_service import get_current_user_id
from services import i18n
from services.timeutil import utc_iso
from services.workspace_presets import IMAGE_SELECTION_FIELDS
from prompts.grading_prompt import (
    GRADING_TEXT_PROMPT_TEMPLATE,
    GRADING_WORKSPACE_PROMPT_TEMPLATE,
    GRADING_UPLOAD_PROMPT_TEMPLATE,
)
from prompts.creation_prompt import UNIFIED_TASK_PROMPT_TEMPLATE
from prompts.workspace_task_prompt import (
    WORKSPACE_TASK_PROMPT_TEMPLATE,
    DATASET_CATALOG,
)
from prompts.script_prompt import SCRIPT_SECTION_PROMPT_TEMPLATE
from prompts.slides_prompt import SLIDES_PROMPT_TEMPLATE
from prompts.markdown_manual import (
    SCRIPT_MARKDOWN_MANUAL,
    SLIDES_MARKDOWN_MANUAL,
    SCRIPT_CONTENT_EDITS_SPEC,
    SLIDES_CONTENT_EDITS_SPEC,
)
from prompts.mc_task_prompt import MC_TASK_PROMPT_TEMPLATE
from prompts.hint_prompt import SOCRATIC_HINT_PROMPT_TEMPLATE
from services.llm_context import STUDENT_SYSTEM_PROMPT
from prompts.script_question_prompt import SCRIPT_FOLLOW_UP_PROMPT_TEMPLATE, SCRIPT_QUESTION_PROMPT_TEMPLATE
from prompts.report_prompt import COURSE_REPORT_PROMPT_TEMPLATE, STUDENT_REPORT_PROMPT_TEMPLATE
from prompts.applet_prompt import APPLET_PROMPT_TEMPLATE
from prompts.applet_task_prompt import APPLET_TASK_PROMPT_TEMPLATE
from prompts.svg_prompt import SVG_PROMPT_TEMPLATE
from prompts.import_prompt import (
    FILE_SUMMARY_PROMPT_TEMPLATE,
    SCRIPT_PLANNER_PROMPT_TEMPLATE,
    SLIDES_PLANNER_PROMPT_TEMPLATE,
    TASKS_PLANNER_PROMPT_TEMPLATE,
    TASKS_GENERATE_PROMPT_TEMPLATE,
    CONVERT_CHAPTER_PROMPT_TEMPLATE,
    CHAPTER_SUMMARY_PROMPT_TEMPLATE,
    SLIDE_DECK_PROMPT_TEMPLATE,
    GATHER_PROMPT_TEMPLATE,
    REF_EXTRACT_PROMPT_TEMPLATE,
    PAGE_TRANSCRIBE_PROMPT_TEMPLATE,
    IMAGE_TRIAGE_PROMPT_TEMPLATE,
    DECK_SUMMARY_PROMPT_TEMPLATE,
    SCRIPT_FORMAT_SPEC,
    SLIDE_FORMAT_SPEC,
    LABEL_RULES_SCRIPT,
    LABEL_RULES_SLIDES,
)

logger = logging.getLogger(__name__)

# Report timeout is higher because the prompt can be very large
REPORT_TIMEOUT = int(os.getenv("REPORT_TIMEOUT", "180"))
# Applet generation: complete HTML document → longer budget + more tokens
APPLET_TIMEOUT = int(os.getenv("APPLET_TIMEOUT", "600"))
APPLET_MAX_TOKENS = int(os.getenv("APPLET_MAX_TOKENS", "40000"))
# Slide deck generation: decks can be long (many slides + speaker notes)
SLIDES_MAX_TOKENS = int(os.getenv("SLIDES_MAX_TOKENS", "16384"))
# Continuing truncated answers (finish_reason=length): max. follow-up queries
LLM_MAX_CONTINUATIONS = int(os.getenv("LLM_MAX_CONTINUATIONS", "4"))


# ── LLM debug log (persistent, last 7 days) ────────────────────
# Logs every LLM call for the admin console (tab "LLM debug log").
# Stored in the database (table llm_debug_entries, survives
# server restarts); old entries are purged automatically
# (TTL + size/entry limits).
_LLM_DEBUG_TTL = timedelta(days=7)
_LLM_DEBUG_MAX_FIELD = 200_000        # max. chars per text field
_LLM_DEBUG_MAX_TOTAL_CHARS = 5_000_000  # max. total size of all entries
_LLM_DEBUG_MAX_DB_ENTRIES = 500       # max. entries stored in the DB
_LLM_DEBUG_PURGE_INTERVAL = 3600      # purge interval in seconds

_llm_debug_lock = threading.Lock()
_llm_debug_last_purge = 0.0


def _debug_truncate(text: Optional[str]) -> str:
    """Limits a log field to _LLM_DEBUG_MAX_FIELD chars (memory protection)."""
    if not text:
        return ""
    if len(text) <= _LLM_DEBUG_MAX_FIELD:
        return text
    return text[:_LLM_DEBUG_MAX_FIELD] + f"\n… [truncated: {len(text) - _LLM_DEBUG_MAX_FIELD} more chars]"


def _debug_caller_label() -> str:
    """Determines the label from the name of the calling service method.

    Walks the call stack past the internal helpers (_call_plain/_call_with_json),
    e.g. grade_text_task → GRADE_TEXT_TASK, import_convert_chapter →
    IMPORT_CONVERT_CHAPTER. So that all callers are logged automatically.
    """
    internal = {"_debug_caller_label", "_call_plain", "_call_with_json"}
    try:
        frame = inspect.currentframe()
        frame = frame.f_back if frame else None
        while frame is not None:
            name = frame.f_code.co_name
            if name not in internal and not name.startswith("<"):
                return name.upper()
            frame = frame.f_back
    except Exception:
        pass
    return "UNKNOWN"


def _entry_chars(entry: LLMDebugEntry) -> int:
    """Total size of the text fields of a log entry."""
    return sum(
        len(getattr(entry, key) or "")
        for key in ("system_prompt", "prompt", "response", "thinking", "error")
    )


def _purge_llm_debug_entries(session: Session) -> None:
    """Deletes expired entries and limits size/entry count (oldest first).

    Walks back from the newest entries and keeps as many as the
    limits allow; everything older (incl. older than TTL) is deleted.
    """
    rows = session.exec(select(LLMDebugEntry).order_by(LLMDebugEntry.ts.asc())).all()
    if not rows:
        return
    cutoff = datetime.now() - _LLM_DEBUG_TTL
    keep: list[LLMDebugEntry] = []
    total = 0
    for row in reversed(rows):  # newest first
        if row.ts < cutoff:
            break
        chars = _entry_chars(row)
        if total + chars > _LLM_DEBUG_MAX_TOTAL_CHARS:
            break
        if len(keep) >= _LLM_DEBUG_MAX_DB_ENTRIES:
            break
        total += chars
        keep.append(row)
    keep_ids = {row.id for row in keep}
    for row in rows:
        if row.id not in keep_ids:
            session.delete(row)
    session.commit()


def _maybe_purge_llm_debug() -> None:
    """Runs a purge at most every _LLM_DEBUG_PURGE_INTERVAL seconds."""
    global _llm_debug_last_purge
    if time.monotonic() - _llm_debug_last_purge < _LLM_DEBUG_PURGE_INTERVAL:
        return
    _llm_debug_last_purge = time.monotonic()
    try:
        with Session(engine) as session:
            _purge_llm_debug_entries(session)
    except Exception as e:
        logger.warning(f"LLM debug log: purge failed: {e}")


def record_llm_debug_entry(
    label: str,
    model: str,
    url: str,
    is_public: bool,
    system_prompt: str,
    prompt: str,
    response: str,
    thinking: str = "",
    success: bool = True,
    error: str = "",
    latency_ms: int = 0,
    attempts: int = 1,
) -> None:
    """Appends an LLM call to the persistent debug log (never makes the caller fail).

    The triggering user is taken from the request context (ContextVar, set by
    the auth dependencies) — also in background tasks that inherited it from
    the triggering request.
    """
    try:
        with _llm_debug_lock:
            _maybe_purge_llm_debug()
            with Session(engine) as session:
                session.add(LLMDebugEntry(
                    ts=datetime.now(),
                    label=label,
                    model=model or "",
                    url=url or "",
                    is_public=bool(is_public),
                    user_id=get_current_user_id(),
                    system_prompt=_debug_truncate(system_prompt),
                    prompt=_debug_truncate(prompt),
                    response=_debug_truncate(response),
                    thinking=_debug_truncate(thinking),
                    success=bool(success),
                    error=_debug_truncate(error),
                    latency_ms=int(latency_ms or 0),
                    attempts=int(attempts or 1),
                ))
                session.commit()
    except Exception as e:
        logger.warning(f"LLM debug log: entry could not be saved: {e}")


def _llm_debug_user_names(session: Session, user_ids: set[int]) -> dict[int, str]:
    """user_id → display name (name, fallback username)."""
    if not user_ids:
        return {}
    return {
        u.id: (u.name or u.username)
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()
    }


def get_llm_debug_log(offset: int = 0, limit: int = 20, user_id: Optional[int] = None) -> dict:
    """Paginated debug log (newest first) — ONLY metadata, no full texts.

    The full texts (system prompt/prompt/response/thinking) are only loaded on
    request via get_llm_debug_entry() (lazy loading in the UI).
    Returns: entries (metadata), total, users (distinct for the filter), offset, limit.
    """
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 20), 100))
    try:
        cutoff = datetime.now() - _LLM_DEBUG_TTL
        with Session(engine) as session:
            base = select(LLMDebugEntry).where(LLMDebugEntry.ts >= cutoff)
            if user_id is not None:
                base = base.where(LLMDebugEntry.user_id == user_id)
            rows = session.exec(
                base.order_by(LLMDebugEntry.ts.desc(), LLMDebugEntry.id.desc())
                .offset(offset).limit(limit)
            ).all()
            total = len(
                session.exec(
                    select(LLMDebugEntry.id).where(LLMDebugEntry.ts >= cutoff)
                ).all()
            )
            # All distinct users in the retention window (for the filter dropdown,
            # independent of the currently set user filter)
            distinct_user_ids = {
                u for u in session.exec(
                    select(LLMDebugEntry.user_id)
                    .where(LLMDebugEntry.ts >= cutoff)
                    .where(LLMDebugEntry.user_id.isnot(None))
                    .distinct()
                ).all()
                if u is not None
            }
        user_names: dict[int, str] = {}
        if distinct_user_ids:
            with Session(engine) as session:
                user_names = _llm_debug_user_names(session, distinct_user_ids)
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "users": [
                {"id": uid, "name": name}
                for uid, name in sorted(user_names.items(), key=lambda kv: kv[1].lower())
            ],
            "entries": [
                {
                    "id": row.id,
                    "ts": utc_iso(row.ts),
                    "label": row.label,
                    "user_id": row.user_id,
                    "user": user_names.get(row.user_id),
                    "model": row.model,
                    "url": row.url,
                    "is_public": row.is_public,
                    "success": row.success,
                    "error": (row.error or "")[:300],  # excerpt (full text via detail endpoint)
                    "latency_ms": row.latency_ms,
                    "attempts": row.attempts,
                    # Partial response/thinking before an error (debug log)
                    "response_chars": len(row.response or ""),
                    "thinking_chars": len(row.thinking or ""),
                }
                for row in rows
            ],
        }
    except Exception as e:
        logger.warning(f"LLM debug log: log could not be loaded: {e}")
        return {"total": 0, "offset": offset, "limit": limit, "users": [], "entries": []}


def get_llm_debug_entry(entry_id: int) -> Optional[dict]:
    """Single debug log entry WITH full texts — only on request (lazy loading)."""
    try:
        cutoff = datetime.now() - _LLM_DEBUG_TTL
        with Session(engine) as session:
            row = session.get(LLMDebugEntry, entry_id)
            if row is None or row.ts < cutoff:
                return None
            user_name = None
            if row.user_id is not None:
                u = session.get(User, row.user_id)
                user_name = (u.name or u.username) if u else None
            return {
                "id": row.id,
                "ts": utc_iso(row.ts),
                "label": row.label,
                "user_id": row.user_id,
                "user": user_name,
                "model": row.model,
                "url": row.url,
                "is_public": row.is_public,
                "system_prompt": row.system_prompt,
                "prompt": row.prompt,
                "response": row.response,
                "thinking": row.thinking,
                "success": row.success,
                "error": row.error,
                "latency_ms": row.latency_ms,
                "attempts": row.attempts,
            }
    except Exception as e:
        logger.warning(f"LLM debug log: entry {entry_id} could not be loaded: {e}")
        return None


_CONTINUE_INSTRUCTION = (
    "Your previous answer was cut off because of the output limit. Continue it EXACTLY at "
    "the point where it broke off: output ONLY the missing continuation and start with "
    "the next character — without repeating the lines already written, without "
    "introduction, without comments."
)


def _overlap_len(prev: str, nxt: str, max_check: int = 2000) -> int:
    """Length of the longest prefix of `nxt` that is also a suffix of `prev`
    (overlap in answer continuations, which the model sometimes repeats)."""
    if not nxt:
        return 0
    for n in range(min(max_check, len(nxt)), 0, -1):
        if prev.endswith(nxt[:n]):
            return n
    return 0


def _timeout_error(timeout, content_parts=(), thinking_parts=()) -> str:
    """Timeout error message — incl. a note on how much partial output was logged."""
    base = f"LLM timeout: no answer received within {timeout}s"
    partial = "".join(content_parts)
    thinking = "".join(thinking_parts)
    if not partial and not thinking:
        return base
    return (
        f"{base} (partially logged: {len(partial)} chars answer, "
        f"{len(thinking)} chars thinking)"
    )


def _with_output_language(messages: list) -> list:
    """Append the output-language instruction (course language, s.
    services/i18n.py) to the system prompt — the prompts themselves are English."""
    lang = i18n.course_lang()
    note = (
        f"\n\nOUTPUT LANGUAGE: Write all natural-language output (content, feedback, hints, "
        f"titles, explanations) in {i18n.english_name(lang)}, regardless of the language of these "
        f"instructions. Do not translate code, identifiers, JSON keys, fixed enum values or "
        f"Markdown/AICampus syntax keywords. Exceptions: transcriptions and quotes keep their "
        f"original language; a direct reply to a person's question or chat message follows the "
        f"language that person wrote in."
    )
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            m["content"] += note
            return out
    return [{"role": "system", "content": note.strip()}] + out


class LLMService:
    """
    Client for OpenAI-compatible LLM APIs.

    Usage:
        llm = LLMService()
        result = await llm.grade(task, student_solution)
    """

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ):
        self.api_url = api_url or LLM_API_URL
        self.api_key = api_key or LLM_API_KEY
        self.model = model or LLM_MODEL
        self.temperature = LLM_TEMPERATURE
        self.timeout = LLM_TIMEOUT

        self.client = AsyncOpenAI(
            base_url=self.api_url,
            api_key=self.api_key,
            timeout=self.timeout,
        )

    @staticmethod
    def _render_prompt(template: str, **kwargs: Any) -> str:
        """Substitutes __PLACEHOLDER__ patterns in a prompt template.

        Uses .replace() instead of str.format() or Jinja2, so that curly
        braces in the prompt text (e.g. JSON examples) cause no problems.
        """
        result = template
        for key, value in kwargs.items():
            placeholder = f"__{key.upper()}__"
            result = result.replace(placeholder, str(value))
        return result

    # ── Public methods ───────────────────────────────────────────

    async def grade_text_task(
        self,
        task_description: str,
        model_solution: str,
        student_solution: str,
        max_points: int,
        text_template: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        previous_feedback: str = "",
        config: Optional[dict] = None,
    ):
        """Grades a text task via LLM."""

        prompt = self._render_prompt(
            custom_prompt or GRADING_TEXT_PROMPT_TEMPLATE,
            task_description=task_description,
            model_solution=model_solution,
            student_solution=student_solution,
            max_points=max_points,
            text_template=text_template or "(No template provided)",
            previous_feedback=previous_feedback,
        )

        return await self._call_with_json(prompt, response_format={"type": "json_object"}, config=config)

    async def grade_workspace_task(
        self,
        task_description: str,
        private_files: str,
        student_files: str,
        test_results: str,
        max_points: int,
        custom_prompt: Optional[str] = None,
        previous_feedback: str = "",
        config: Optional[dict] = None,
    ):
        """Grades a workspace task via LLM
        (files + test execution incl. test output metrics)."""

        prompt = self._render_prompt(
            custom_prompt or GRADING_WORKSPACE_PROMPT_TEMPLATE,
            task_description=task_description,
            private_files=private_files,
            student_solution=student_files,
            test_results=test_results,
            max_points=max_points,
            previous_feedback=previous_feedback,
        )

        return await self._call_with_json(prompt, response_format={"type": "json_object"}, config=config)

    async def grade_upload_task(
        self,
        task_description: str,
        model_solution: str,
        model_solution_files: str,
        student_files: str,
        max_points: int,
        custom_prompt: Optional[str] = None,
        previous_feedback: str = "",
        config: Optional[dict] = None,
    ):
        """Grades an upload task via LLM
        (model solution/files + uploaded student files)."""

        prompt = self._render_prompt(
            custom_prompt or GRADING_UPLOAD_PROMPT_TEMPLATE,
            task_description=task_description,
            model_solution=model_solution,
            model_solution_files=model_solution_files,
            student_solution=student_files,
            max_points=max_points,
            previous_feedback=previous_feedback,
        )

        return await self._call_with_json(prompt, response_format={"type": "json_object"}, config=config)

    async def generate_task_fields(
        self,
        topic: str,
        difficulty: str,
        task_type: str,
        max_points: int,
        generate_fields: list[str],
        current_title: str = "",
        current_description: str = "",
        current_model_solution: str = "",
        current_text_template: str = "",
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies the requested fields of a text task via LLM.

        generate_fields: subset of ["title", "description", "model_solution",
        "text_template"].
        The LLM returns JSON with EXACTLY these keys — fields not requested
        are not returned.
        references: course bibliography as text (citation keys) — empty
        if the course has no bibliography.

        Workspace tasks use their own single prompt:
        generate_workspace_task_fields.

        Contains no sensitive student data — therefore uses the public
        endpoint, if configured.
        """
        task_type_description = {
            "text": "Text task",
            "upload": ("Upload task (students submit their solution as a file/zip; "
                       "the model solution text serves as grading criteria here)"),
            "extern": ("External task (graded outside the system, e.g. "
                       "a presentation or grades transferred from other systems; "
                       "students submit nothing; the model solution text = "
                       "grading criteria)"),
        }.get(task_type, task_type)
        generate_list = ", ".join(f'"{f}"' for f in generate_fields)

        prompt = Template(UNIFIED_TASK_PROMPT_TEMPLATE).render(
            course_context=course_context,
            task_type_description=task_type_description,
            topic=topic,
            difficulty=difficulty,
            max_points=max_points,
            generate_list=generate_list,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_model_solution,
            current_text_template=current_text_template,
        )

        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=self._public_config(config)
        )

    async def generate_applet_task_fields(
        self,
        topic: str,
        difficulty: str,
        max_points: int,
        generate_fields: list[str],
        current_title: str = "",
        current_description: str = "",
        current_model_solution: str = "",
        current_params: str = "",
        applet_title: str = "",
        applet_description: str = "",
        applet_code: str = "",
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies an APPLET TASK in ONE LLM call: task
        (title, description, model_solution, applet_params) AND applet
        (applet_title, applet_description, applet_code) — subset.

        applet_*: currently selected applet (context; empty = no applet yet).
        If the code is generated, the applet timeout and token budget apply.

        Contains no sensitive student data — uses the public endpoint,
        if configured.
        """
        generate_list = ", ".join(f'"{f}"' for f in generate_fields)
        prompt = Template(APPLET_TASK_PROMPT_TEMPLATE).render(
            course_context=course_context,
            topic=topic or "(No topic given — revise the task sensibly.)",
            difficulty=difficulty,
            max_points=max_points,
            generate_list=generate_list,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_model_solution,
            current_params=current_params,
            applet_title=applet_title,
            applet_description=applet_description,
            applet_code=applet_code,
        )
        cfg = dict(config or {})
        max_tokens = None
        if "applet_code" in generate_fields:
            cfg["timeout"] = max(cfg.get("timeout", self.timeout), APPLET_TIMEOUT)
            max_tokens = APPLET_MAX_TOKENS
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"},
            config=self._public_config(cfg), max_tokens=max_tokens,
        )

    async def generate_mc_task_fields(
        self,
        topic: str,
        difficulty: str,
        max_points: int,
        generate_fields: list[str],
        current_title: str = "",
        current_description: str = "",
        current_model_solution: str = "",
        current_questions: str = "",
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies the requested fields of an MC TASK in
        ONE LLM call (single prompt): title, description, model_solution,
        mc_questions (subset).

        mc_questions: [{question, points, multi_select,
        options: [{text, correct, feedback}]}] — the LLM also creates the
        feedback per option (shown to students after submitting).

        current_questions: existing questions as JSON text (context for
        change requests) — empty for a new generation.

        Contains no sensitive student data — therefore uses the public
        endpoint, if configured.
        """
        # Suggest a question count matching the points budget
        if max_points <= 3:
            question_count_hint = "2"
        elif max_points <= 6:
            question_count_hint = "2–3"
        else:
            question_count_hint = "3–4"

        generate_list = ", ".join(f'"{f}"' for f in generate_fields)

        prompt = Template(MC_TASK_PROMPT_TEMPLATE).render(
            course_context=course_context,
            topic=topic or "(No topic given — revise the task sensibly.)",
            difficulty=difficulty,
            max_points=max_points,
            question_count_hint=question_count_hint,
            generate_list=generate_list,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_model_solution,
            current_questions=current_questions,
        )

        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=self._public_config(config)
        )

    async def generate_workspace_task_fields(
        self,
        topic: str,
        difficulty: str,
        max_points: int,
        generate_fields: list[str],
        current_title: str = "",
        current_description: str = "",
        current_model_solution: str = "",
        current_env: Optional[dict] = None,
        current_files: Optional[list[dict]] = None,
        engines: Optional[list[dict]] = None,
        image_specs: Optional[list[dict]] = None,
        require_image_selection: bool = True,
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies the requested fields of a workspace task
        in ONE LLM call (single prompt): title, description,
        model_solution (outline + grading criteria), env, files
        (full text OR local file "edits"), folders,
        delete_files (ONLY with existing files) — plus
        workspace_image/workspace_engines/proposed_image_spec if
        require_image_selection (the LLM proposes, it never commands the
        infrastructure; validation server-side).

        generate_fields is passed in PROCESSING ORDER
        (implementation first, then solution outline/criteria, then
        description/title) — the template tells the LLM to follow exactly
        this order.
        current_env: existing environment fields
        {workspace_timeout, workspace_cpu, workspace_memory, workspace_internet,
        workspace_main_file} as prompt context (JSON).
        current_files: existing task files [{path, content}] as context.
        engines: compute engines of the course [{name, healthy, gpu_info,
        installed_specs: [{name, dockerfile}]}] (prompt context for
        workspace_engines + the matching image+engine pair).
        image_specs: image specs [{name, scope, base, dockerfile}]
        (prompt context for workspace_image/proposed_image_spec).

        Contains no student data — uses the public endpoint, if configured.
        """
        import json as _json
        mandatory = list(IMAGE_SELECTION_FIELDS) if require_image_selection else []
        generate_list = ", ".join(
            f'"{f}"' for f in generate_fields + mandatory
        )

        prompt = Template(WORKSPACE_TASK_PROMPT_TEMPLATE).render(
            course_context=course_context,
            topic=topic or "(No topic given — revise the task sensibly.)",
            difficulty=difficulty,
            max_points=max_points,
            generate_list=generate_list,
            dataset_catalog=DATASET_CATALOG,
            engines=engines or [],
            image_specs=image_specs or [],
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_model_solution,
            current_env=_json.dumps(current_env or {}, ensure_ascii=False, indent=2),
            current_files=current_files or [],
            require_image_selection=require_image_selection,
        )

        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=self._public_config(config)
        )

    async def generate_image_spec(
        self,
        description: str,
        name: Optional[str] = None,
        current_dockerfile: Optional[str] = None,
        config: Optional[dict] = None,
    ):
        """The LLM generates a complete Dockerfile (image spec) from a
        description. The result is
        a DRAFT: validated here (Dockerfile rules), confirmed by the
        tutor/prof in the UI, only then saved/installed.

        With current_dockerfile: the LLM adapts the existing Dockerfile
        (description = change request) instead of creating a new one.

        The name comes from the given name param (the Dockerfile
        itself contains no name).

        Returns {success, dockerfile?, name?, error?}.
        """
        from prompts.image_spec_prompt import IMAGE_SPEC_PROMPT_TEMPLATE
        from compute_agent.image_spec import ImageSpecError, validate

        prompt = Template(IMAGE_SPEC_PROMPT_TEMPLATE).render(
            description=description or "(No description given)",
            name=name or "",
            current_dockerfile=current_dockerfile or "",
        )
        result = await self._call_plain(prompt, config=self._public_config(config),
                                        max_tokens=4096)
        if not result.get("success"):
            return {"success": False,
                    "error": result.get("error", "LLM error")}
        dockerfile = self._extract_code_block(result.get("raw_response") or "")
        if not dockerfile or dockerfile == "(no answer)":
            return {"success": False, "error": "LLM returned no Dockerfile."}
        try:
            validate(dockerfile)
        except ImageSpecError as e:
            return {"success": False, "error": f"LLM Dockerfile invalid: {e}"}
        return {"success": True, "dockerfile": dockerfile,
                "name": (name or "").strip()}

    @staticmethod
    def _extract_code_block(text: str) -> str:
        """Extract a code block from the LLM answer (code fence optional,
        any language tag, e.g. yaml/dockerfile)."""
        import re as _re
        m = _re.search(r"```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)```", text, _re.DOTALL)
        if m:
            return m.group(1).strip()
        return text.strip()

    async def generate_script_section(
        self,
        course_name: str,
        topic: str,
        generate_fields: list[str],
        current_title: str = "",
        current_content: str = "",
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies the requested fields of a script chapter via LLM.

        topic: unified field from the UI (topic of the chapter and/or
        concrete change requests).
        generate_fields: subset of ["title", "content", "summary"].
        course_context: course-wide COURSE CONTEXT (services/llm_context.tutor_course_context:
        chapters + label index, media, tasks, references) — at the very start of the prompt.
        The LLM returns JSON with a subset of the requested keys —
        omitted keys = the field stays unchanged (empty field in the
        response, the frontend keeps the existing value). For local changes
        to existing content it can return "content_edits" (list of edit objects)
        instead of "content" — they are applied to the existing content
        server-side (api.script._apply_content_edits).

        Contains no sensitive student data — therefore uses the public
        endpoint, if configured.
        """
        generate_list = ", ".join(f'"{f}"' for f in generate_fields)

        prompt = Template(SCRIPT_SECTION_PROMPT_TEMPLATE).render(
            course_context=course_context,
            course_name=course_name,
            topic=topic or "(No topic given — revise the chapter sensibly.)",
            generate_list=generate_list,
            current_title=current_title,
            current_content=current_content,
            markdown_manual=SCRIPT_MARKDOWN_MANUAL,
            edits_spec=SCRIPT_CONTENT_EDITS_SPEC,
        )

        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=self._public_config(config)
        )

    async def generate_slide_deck(
        self,
        course_name: str,
        topic: str,
        minutes: int,
        generate_fields: list[str],
        current_title: str = "",
        current_content: str = "",
        chapters: Optional[list[dict]] = None,
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Generates/modifies a slide deck (lecture slides) via LLM.

        topic: unified field from the UI (topic of the deck and/or
        concrete change requests, e.g. "create slides for chapter 3").
        minutes: duration of the presentation in minutes → the LLM plans the
        number of slides accordingly (guideline 1.5–2 min/slide).
        generate_fields: subset of ["title", "content", "summary"].
        chapters: [{title, content}] of the script chapters (truncated content as
        slide basis; the labels are in course_context).
        course_context: course-wide COURSE CONTEXT (services/llm_context.tutor_course_context).
        current_content: existing deck — for referencing slides in
        "content_edits" it comes with explicit numbers ("%% Folie N %%" markers, kept
        literally; s. slides_service.numbered_slide_content); the markers are NOT
        deck content and are not returned by the LLM.
        The LLM returns JSON with a subset of the requested keys —
        omitted keys = the field stays unchanged (empty field in the
        response, the frontend keeps the existing value). For local changes
        to existing content it can return "content_edits" (list of edit objects)
        instead of "content" — they are applied to the existing content
        server-side (slides_service.apply_slide_edits).

        Contains no sensitive student data — therefore uses the public
        endpoint, if configured.
        """
        generate_list = ", ".join(f'"{f}"' for f in generate_fields)

        prompt = Template(SLIDES_PROMPT_TEMPLATE).render(
            course_context=course_context,
            course_name=course_name,
            topic=topic or "(No topic given — create a sensible deck or revise the existing deck.)",
            minutes=minutes,
            generate_list=generate_list,
            chapters=chapters or [],
            current_title=current_title,
            current_content=current_content,
            markdown_manual=SLIDES_MARKDOWN_MANUAL,
            edits_spec=SLIDES_CONTENT_EDITS_SPEC,
        )

        return await self._call_with_json(
            prompt,
            response_format={"type": "json_object"},
            config=self._public_config(config),
            max_tokens=SLIDES_MAX_TOKENS,
        )

    async def generate_applet(
        self,
        prompt: str,
        generate_fields: Optional[list[str]] = None,
        existing_media: str = "",
        current_title: str = "",
        current_description: str = "",
        image_data_url: Optional[str] = None,
        console_errors: Optional[list[str]] = None,
        config: Optional[dict] = None,
        format: str = "html",
    ):
        """Generates/revises an applet (HTML or SVG) via LLM.

        prompt: what the applet should show/enable (or change request
        with existing_media).
        generate_fields: subset of ["title", "description", "media"]
        the LLM may return in its JSON answer (default: all) —
        fields not requested stay unchanged. The LLM does NOT have to
        change all of them if the instruction does not affect them (omitting
        the key = unchanged).
        existing_media: current applet code, HTML OR SVG (refinement).
        current_title/current_description: existing metadata (context for
        the LLM, e.g. for "only change the title").
        image_data_url: optional reference image (data URL, e.g. medium from
        the library or uploaded/drawn) — attached multimodally;
        the LLM uses it as a basis (conversion/sketch).
        console_errors: optional web console errors from the applet preview
        (error message + stack) — serve the LLM as a diagnostic hint
        (only HTML applets running in the preview).
        format: "html" (default) OR "svg" — selects the prompt template.
        The LLM returns JSON with a subset of the requested keys
        ({"media" OR "media_edits", "title", "description"}) — NOT
        saved here (preview-first in the Applet Studio).

        Applets contain no student data — uses the public endpoint,
        if configured.
        """
        generate_list = ", ".join(
            f'"{f}"' for f in (generate_fields or ["title", "description", "media"])
        )
        template = SVG_PROMPT_TEMPLATE if format == "svg" else APPLET_PROMPT_TEMPLATE
        tpl = Template(template).render(
            prompt=prompt,
            generate_list=generate_list,
            existing_media=existing_media,
            current_title=current_title,
            current_description=current_description,
            has_image=bool(image_data_url),
            console_errors=console_errors or [],
        )

        # Complete HTML document → generous timeout + token budget.
        cfg = dict(config or {})
        cfg["timeout"] = max(cfg.get("timeout", self.timeout), APPLET_TIMEOUT)

        return await self._call_with_json(
            tpl,
            response_format={"type": "json_object"},
            config=self._public_config(cfg),
            max_tokens=APPLET_MAX_TOKENS,
            images=[image_data_url] if image_data_url else None,
        )

    async def generate_socratic_hint(
        self,
        task_description: str,
        model_solution: str,
        text_template: str,
        current_solution: str,
        previous_submissions: str,
        hint_history: str,
        student_question: str,
        course_context: str = "",
        mc_context: str = "",
        workspace_files: str = "",
        custom_prompt: Optional[str] = None,
        config: Optional[dict] = None,
    ):
        """Generates a Socratic hint for a student.

        Uses the Socratic method: asks questions, gives targeted hints,
        but never reveals the direct solution.

        Returns JSON with:
            hint: Markdown-formatted text
            suggestion_type: 'question' | 'hint' | 'encouragement' | 'correction'
        """
        prompt = self._render_prompt(
            custom_prompt or SOCRATIC_HINT_PROMPT_TEMPLATE,
            task_description=task_description,
            model_solution=model_solution,
            text_template=text_template or "(No template provided)",
            current_solution=current_solution or "(No solution yet)",
            previous_submissions=previous_submissions or "(No previous submissions)",
            hint_history=hint_history or "(This is the first question)",
            student_question=student_question,
            course_context=course_context,
            mc_context=mc_context,
            workspace_files=workspace_files,
        )

        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            system_prompt=STUDENT_SYSTEM_PROMPT,
        )

    async def convert_image_to_latex(
        self,
        image_base64: str,
        mime_type: str = "image/png",
        config: Optional[dict] = None,
    ):
        """Converts a photo of a handwritten note with formulas into Markdown with LaTeX.

        Uses the multimodal capabilities of the LLM to analyze the image
        and return the contained text, graphs and formula(s) as Markdown with LaTeX code.

        Runs streamed, so that on timeout the (partial) output received so far
        is kept and ends up in the debug log — this shows what the model
        got stuck on. Reasoning is disabled
        (vLLM chat_template_kwargs): transcription needs no thinking, and
        the slow thinking in particular used to exceed the timeout limit.
        """
        client = self._get_client(config)
        model = config.get("model", self.model) if config else self.model
        timeout = config.get("timeout", self.timeout) if config else self.timeout
        is_temp = config is not None
        url, model, is_public = self._effective_endpoint(config)

        max_retries = 2
        last_error = None
        total_ms = 0
        last_content = ""
        last_thinking = ""

        image_prompt_text = (
            "Transcribe the content of this photo: text as Markdown, formulas as LaTeX, "
            "diagrams (e.g. with boxes, arrows or trees) as a ```mermaid ... ``` block. "
            "Your answer IS Markdown itself — output it directly, without a code fence "
            "around it (no ```markdown). "
            "If the image contains neither text nor formulas, return an empty answer."
        )
        # Image base64 is NOT logged (memory + privacy)
        log_prompt = f"[IMAGE: {mime_type}, {len(image_base64)} chars base64] {image_prompt_text}"

        system_prompt = (
            "Your answer IS Markdown itself: start directly with the content and never wrap the "
            "answer in a code block (no ```markdown, no ```text, no other fence). "
            "Give no explanations or comments — only the transcribed content. "
            "You are an expert in recognizing text, diagrams and mathematical formulas in images. "
            "Use ```mermaid ... ``` for diagrams (flowcharts, tree diagrams, arrow diagrams, "
            "graphs with nodes and edges), $ ... $ for inline math and $$ ... $$ for display math. "
            "Reproduce diagrams as faithfully as possible: layout direction (graph TD or LR), "
            "node shapes ([..] rectangle, (..) rounded, {..} rhombus/decision, ((..)) circle, {{..}} hexagon), "
            "edges (solid, dashed, thick, with/without arrowhead, edge labels) and colors via classDef if applicable. "
            "Node IDs short and without special characters (? or . may only appear in the label)."
        )

        messages = [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime_type};base64,{image_base64}"
                        },
                    },
                    {
                        "type": "text",
                        "text": image_prompt_text,
                    },
                ],
            },
        ]

        # Transcription needs no reasoning: thinking off (vLLM).
        no_thinking_body = {"chat_template_kwargs": {"enable_thinking": False}}

        deadline = time.monotonic() + timeout

        for attempt in range(max_retries):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = _timeout_error(timeout)
                logger.warning(f"convert_image_to_latex total timeout")
                break

            content_parts: list = []
            thinking_parts: list = []

            try:
                start = time.time()

                try:
                    await self._stream_completion(
                        client,
                        {
                            "model": model,
                            "messages": messages,
                            "temperature": 0.0,
                            "extra_body": no_thinking_body,
                        },
                        remaining,
                        content_parts,
                        thinking_parts,
                    )
                except BadRequestError:
                    # Provider without vLLM support rejects chat_template_kwargs
                    # (e.g. OpenAI) — retry without the thinking optimization.
                    await self._stream_completion(
                        client,
                        {
                            "model": model,
                            "messages": messages,
                            "temperature": 0.0,
                        },
                        remaining,
                        content_parts,
                        thinking_parts,
                    )

                elapsed = time.time() - start
                total_ms += round(elapsed * 1000)
                content = "".join(content_parts).strip()
                thinking = "".join(thinking_parts)
                last_content = content or "(no answer)"
                last_thinking = thinking

                if is_temp:
                    await client.close()

                record_llm_debug_entry(
                    label="CONVERT_IMAGE_TO_LATEX", model=model, url=url, is_public=is_public,
                    system_prompt=system_prompt, prompt=log_prompt,
                    response=last_content, thinking=last_thinking,
                    success=True, latency_ms=total_ms, attempts=attempt + 1,
                )
                return {
                    "success": True,
                    "data": {"latex": content},
                    "latency_ms": round(elapsed * 1000),
                    "raw_response": content,
                }

            except asyncio.TimeoutError:
                last_content = "".join(content_parts) or last_content
                last_thinking = "".join(thinking_parts) or last_thinking
                last_error = _timeout_error(timeout, content_parts, thinking_parts)
                logger.warning(
                    f"convert_image_to_latex timeout (attempt {attempt+1}/{max_retries}), "
                    f"partial: {len(''.join(content_parts))} chars answer, "
                    f"{len(''.join(thinking_parts))} chars thinking"
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

            except Exception as e:
                last_content = "".join(content_parts) or last_content
                last_thinking = "".join(thinking_parts) or last_thinking
                last_error = str(e)
                logger.error(f"convert_image_to_latex error: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

        if is_temp:
            await client.close()

        record_llm_debug_entry(
            label="CONVERT_IMAGE_TO_LATEX", model=model, url=url, is_public=is_public,
            system_prompt=system_prompt, prompt=log_prompt,
            response=last_content, thinking=last_thinking,
            success=False, error=last_error, latency_ms=total_ms, attempts=max_retries,
        )
        return {
            "success": False,
            "error": last_error,
            "data": {"latex": ""},
            "latency_ms": 0,
            "raw_response": last_content,
        }

    @staticmethod
    def _extract_thinking_delta(delta) -> str:
        """Extracts optional reasoning/thinking from a streaming delta.

        Depending on the provider (e.g. Qwen3 via vLLM/Ollama) the reasoning is in
        reasoning_content/reasoning — sometimes only in model_extra.
        """
        for attr in ("reasoning_content", "reasoning"):
            value = getattr(delta, attr, None)
            if isinstance(value, str) and value:
                return value
        extra = getattr(delta, "model_extra", None)
        if isinstance(extra, dict):
            for key in ("reasoning_content", "reasoning"):
                value = extra.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    @staticmethod
    async def _stream_completion(
        client,
        create_kwargs: dict,
        timeout: float,
        content_parts: list,
        thinking_parts: list,
    ) -> str:
        """Streams a chat completion and collects the parts into the given lists.

        Returns the finish_reason of the last chunk. On timeout the
        stream is aborted and asyncio.TimeoutError is raised — the parts
        received so far remain in the lists, so that the caller
        can log the partial output in the debug log.
        """
        kwargs = dict(create_kwargs)
        kwargs["stream"] = True
        kwargs["messages"] = _with_output_language(kwargs.get("messages") or [])

        async def _run() -> str:
            stream = await client.chat.completions.create(**kwargs)
            try:
                finish = ""
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta is not None:
                        if delta.content:
                            content_parts.append(delta.content)
                        reasoning = LLMService._extract_thinking_delta(delta)
                        if reasoning:
                            thinking_parts.append(reasoning)
                    if chunk.choices[0].finish_reason:
                        finish = chunk.choices[0].finish_reason
                return finish
            finally:
                try:
                    await stream.close()
                except Exception:
                    pass

        return await asyncio.wait_for(_run(), timeout=timeout)

    async def _describe_media(
        self,
        media_part: dict,
        log_hint: str,
        prompt_text: str,
        system_prompt: str,
        label: str,
        config: Optional[dict] = None,
    ):
        """Shared LLM call for describing course media (image/video).

        media_part: ready OpenAI content part (image_url or video_url) with
        data:... URL — the base64 is NOT logged (memory + privacy).
        """
        client = self._get_client(config)
        model = config.get("model", self.model) if config else self.model
        timeout = config.get("timeout", self.timeout) if config else self.timeout
        is_temp = config is not None
        url, model, is_public = self._effective_endpoint(config)

        max_retries = 2
        last_error = None
        total_ms = 0
        last_content = ""
        last_thinking = ""

        log_prompt = f"{log_hint} {prompt_text}"

        deadline = time.monotonic() + timeout

        for attempt in range(max_retries):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = _timeout_error(timeout)
                logger.warning(f"{label} total timeout")
                break

            # Collector lists over the whole attempt: on timeout/error the
            # partial output is kept here (debug log).
            attempt_content: list = []
            attempt_thinking: list = []

            try:
                start = time.time()

                await self._stream_completion(
                    client,
                    {
                        "model": model,
                        "messages": [
                            {
                                "role": "system",
                                "content": system_prompt,
                            },
                            {
                                "role": "user",
                                "content": [media_part, {"type": "text", "text": prompt_text}],
                            },
                        ],
                        "temperature": 0.0,
                    },
                    remaining,
                    attempt_content,
                    attempt_thinking,
                )

                elapsed = time.time() - start
                total_ms += round(elapsed * 1000)
                content = "".join(attempt_content)
                last_content = content
                last_thinking = "".join(attempt_thinking)

                result = None
                if content:
                    try:
                        result = json.loads(content)
                    except json.JSONDecodeError:
                        result = self._extract_json(content)
                if result is None or not isinstance(result.get("description"), str):
                    last_error = "LLM returned no valid JSON"
                    logger.warning(f"{label} JSON extraction failed (attempt {attempt+1}/{max_retries})")
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1 * (attempt + 1))
                    continue

                if is_temp:
                    await client.close()

                record_llm_debug_entry(
                    label=label, model=model, url=url, is_public=is_public,
                    system_prompt=system_prompt, prompt=log_prompt,
                    response=content, thinking=last_thinking,
                    success=True, latency_ms=total_ms, attempts=attempt + 1,
                )
                return {
                    "success": True,
                    "data": {
                        "title": (result.get("title") or "").strip(),
                        "description": (result.get("description") or "").strip(),
                    },
                    "latency_ms": round(elapsed * 1000),
                    "raw_response": content,
                }

            except asyncio.TimeoutError:
                last_content = "".join(attempt_content) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = _timeout_error(timeout, attempt_content, attempt_thinking)
                logger.warning(f"{label} timeout (attempt {attempt+1}/{max_retries})")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

            except Exception as e:
                last_content = "".join(attempt_content) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = str(e)
                logger.error(f"{label} error: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

        if is_temp:
            await client.close()

        record_llm_debug_entry(
            label=label, model=model, url=url, is_public=is_public,
            system_prompt=system_prompt, prompt=log_prompt,
            response=last_content, thinking=last_thinking,
            success=False, error=last_error, latency_ms=total_ms, attempts=max_retries,
        )
        return {
            "success": False,
            "error": last_error,
            "data": {"title": "", "description": ""},
            "latency_ms": 0,
            "raw_response": last_content,
        }

    _MEDIA_DESCRIBE_PROMPT = (
        "Describe this medium for a course media library. "
        "The title is used in Markdown references, the "
        "description helps to embed the medium correctly in the script, "
        "slides or tasks."
    )
    _MEDIA_DESCRIBE_JSON_RULE = (
        'Answer ONLY with a JSON object of the form {"title": "...", "description": "..."} '
        "without code blocks or explanations."
    )

    async def describe_media_image(
        self,
        image_base64: str,
        mime_type: str = "image/png",
        config: Optional[dict] = None,
    ):
        """Creates a title and a short description for a course medium via LLM.

        Uses the multimodal capabilities of the LLM to analyze the image.

        Returns JSON with:
            title, description
        """
        system_prompt = (
            "You are an expert in describing course media (figures, diagrams, "
            "plots, photos) in teaching materials. Analyze the image and create "
            "(1) a short, meaningful title (max. 8 words, not a full sentence) and "
            "(2) a precise description (2-4 sentences) explaining what the medium shows and "
            f"which teaching content it illustrates. {self._MEDIA_DESCRIBE_JSON_RULE}"
        )
        return await self._describe_media(
            media_part={"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{image_base64}"}},
            log_hint=f"[IMAGE: {mime_type}, {len(image_base64)} chars base64]",
            prompt_text=self._MEDIA_DESCRIBE_PROMPT,
            system_prompt=system_prompt,
            label="DESCRIBE_MEDIA_IMAGE",
            config=config,
        )

    async def describe_media_video(
        self,
        video_base64: str,
        config: Optional[dict] = None,
    ):
        """Creates a title and a short description for a course video (mp4) via LLM.

        The LLM analyzes the video (visual sequence + audio track, if present).

        Returns JSON with:
            title, description
        """
        system_prompt = (
            "You are an expert in describing course media (videos) in teaching materials. "
            "Analyze the VIDEO (visual sequence and audio track, if present) and create "
            "(1) a short, meaningful title (max. 8 words, not a full sentence) and "
            "(2) a precise description (2-4 sentences) explaining what the video shows and "
            f"which teaching content it illustrates. {self._MEDIA_DESCRIBE_JSON_RULE}"
        )
        return await self._describe_media(
            media_part={"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{video_base64}"}},
            log_hint=f"[VIDEO: {len(video_base64)} chars base64]",
            prompt_text=self._MEDIA_DESCRIBE_PROMPT,
            system_prompt=system_prompt,
            label="DESCRIBE_MEDIA_VIDEO",
            config=config,
        )

    async def generate_course_report(
        self,
        course_name: str,
        tasks_data: str,
        students_data: str,
        config: Optional[dict] = None,
    ):
        """Generates a detailed course performance report as Markdown.

        Analyzes the data of all filtered tasks and students and creates
        a structured report for tutors.

        Args:
            course_name: name of the course
            tasks_data: formatted text with task information (title, type, points, etc.)
            students_data: formatted text with student data (submissions, feedback, hints)
            config: optional LLM configuration per course

        Returns:
            Dict with "success", "data"{"report": markdown_text}, "latency_ms", "raw_response"
        """
        prompt = self._render_prompt(
            COURSE_REPORT_PROMPT_TEMPLATE,
            course_name=course_name,
            tasks_data=tasks_data,
            students_data=students_data,
        )

        result = await self._call_plain(prompt, config=config)

        # Adapt the return format to use "report" instead of "model_solution"
        if result["success"]:
            result["data"] = {"report": result["data"]["model_solution"]}

        return result

    async def generate_student_report(
        self,
        course_name: str,
        tasks_data: str,
        student_data: str,
        config: Optional[dict] = None,
    ):
        """Generates a personal performance report for a student as Markdown.

        Analyzes the data of the student's filtered tasks and creates
        a structured report with tips and recommendations for improvement.

        Args:
            course_name: name of the course
            tasks_data: formatted text with task information (title, type, points, etc.)
            student_data: formatted text with the student's personal data
                (submissions, feedback, hints, working time)
            config: optional LLM configuration per course

        Returns:
            Dict with "success", "data"{"report": markdown_text}, "latency_ms", "raw_response"
        """
        prompt = self._render_prompt(
            STUDENT_REPORT_PROMPT_TEMPLATE,
            course_name=course_name,
            tasks_data=tasks_data,
            student_data=student_data,
        )

        result = await self._call_plain(prompt, config=config)

        # Adapt the return format to use "report" instead of "model_solution"
        if result["success"]:
            result["data"] = {"report": result["data"]["model_solution"]}

        return result

    async def answer_script_question(
        self,
        course_name: str,
        section_context: str,
        quote_context: str,
        question_history: str,
        student_question: str,
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Answers a student question about the script (free text, no JSON).

        section_context: Markdown content of the quoted chapter (possibly truncated)
            or a note that the question is general.
        quote_context: the student's text selection or a note that there is none.
        course_context: COURSE CONTEXT (services/llm_context.student_course_context).
        question_history: the student's recent questions (context).

        Returns:
            Dict with "success", "data"{"text": markdown}, "latency_ms", "raw_response"
        """
        prompt = self._render_prompt(
            SCRIPT_QUESTION_PROMPT_TEMPLATE,
            course_name=course_name,
            section_context=section_context,
            quote_context=quote_context,
            course_context=course_context,
            question_history=question_history,
            student_question=student_question,
        )

        result = await self._call_plain(prompt, config=config, system_prompt=STUDENT_SYSTEM_PROMPT)

        # Adapt the return format: "text" instead of "model_solution"
        if result["success"]:
            result["data"] = {"text": result["data"]["model_solution"]}

        return result

    async def maybe_answer_script_follow_up(
        self,
        course_name: str,
        section_context: str,
        quote_context: str,
        thread_text: str,
        author_name: str,
        author_role: str,
        new_message: str,
        course_context: str = "",
        config: Optional[dict] = None,
    ):
        """Checks whether a new human message in a script question thread
        addresses the AI (follow-up question/challenge), and answers it if so.

        thread_text: chronological history (question + previous answers incl.
            names/roles; the AI speaks there as "AICampus (AI)").
        author_name/author_role: sender of the new message.

        Returns:
            Dict with "success", "data"{"respond": bool, "answer": markdown},
            "latency_ms", "raw_response" — "answer" is empty if respond=False.
        """
        prompt = self._render_prompt(
            SCRIPT_FOLLOW_UP_PROMPT_TEMPLATE,
            course_name=course_name,
            section_context=section_context,
            quote_context=quote_context,
            course_context=course_context,
            thread_text=thread_text,
            author_name=author_name,
            author_role=author_role,
            new_message=new_message,
        )

        result = await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            system_prompt=STUDENT_SYSTEM_PROMPT,
        )

        # Normalize data (respond=bool, answer=str, possibly empty)
        if result["success"] and isinstance(result.get("data"), dict):
            data = result["data"]
            respond_raw = data.get("respond", False)
            if isinstance(respond_raw, str):
                # The model sometimes returns "true"/"false" as a string
                respond = respond_raw.strip().lower() in ("true", "1", "ja", "yes")
            else:
                respond = bool(respond_raw)
            answer = str(data.get("answer") or "").strip()
            result["data"] = {"respond": respond, "answer": answer if respond else ""}

        return result

    # ── Import (course materials from zip) ─────────────────────

    async def import_analyze_file(
        self,
        filename: str,
        line_range: str,
        chunk_text: str,
        config: Optional[dict] = None,
    ):
        """Structure digest (JSON) for a text chunk: summary + headings."""
        prompt = self._render_prompt(
            FILE_SUMMARY_PROMPT_TEMPLATE,
            filename=filename,
            line_range=line_range,
            chunk_text=chunk_text,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config
        )

    async def import_script_planner_step(
        self,
        file_tree: str,
        digests: str,
        main_tex: str,
        previous_plan: str,
        steps: str,
        config: Optional[dict] = None,
    ):
        """One step of the agentic script chapter planner (JSON action).

        previous_plan: earlier proposals (title + description) or "(none)";
        the new plan REPLACES the old list.
        """
        prompt = self._render_prompt(
            SCRIPT_PLANNER_PROMPT_TEMPLATE,
            file_tree=file_tree,
            digests=digests,
            main_tex=main_tex,
            previous_plan=previous_plan,
            steps=steps,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            max_tokens=32768,
        )

    async def import_slides_planner_step(
        self,
        file_tree: str,
        digests: str,
        zip_decks: str,
        previous_plan: str,
        steps: str,
        config: Optional[dict] = None,
    ):
        """One step of the agentic slides planner (JSON action).

        previous_plan: earlier proposals (title + description) or "(none)";
        the new plan REPLACES the old list.
        """
        prompt = self._render_prompt(
            SLIDES_PLANNER_PROMPT_TEMPLATE,
            file_tree=file_tree,
            digests=digests,
            zip_decks=zip_decks,
            previous_plan=previous_plan,
            steps=steps,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            max_tokens=32768,
        )

    async def import_tasks_planner_step(
        self,
        file_tree: str,
        digests: str,
        previous_plan: str,
        steps: str,
        config: Optional[dict] = None,
    ):
        """One step of the agentic task planner (JSON action).

        previous_plan: earlier proposals (title + description) or "(none)";
        the new plan REPLACES the old list.
        """
        prompt = self._render_prompt(
            TASKS_PLANNER_PROMPT_TEMPLATE,
            file_tree=file_tree,
            digests=digests,
            previous_plan=previous_plan,
            steps=steps,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            max_tokens=32768,
        )

    async def import_generate_task(
        self,
        title: str,
        task_type: str,
        points: int,
        script_context: str,
        media: str,
        references: str,
        source_text: str,
        config: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ):
        """Verbatim conversion of ONE exercise (text/MC) — 1 LLM call (JSON).

        script_context: script chapters (title + summary, incl. labels) for
        @fig:/@eq: cross-references; media/references: course context for embeddings.
        """
        prompt = self._render_prompt(
            TASKS_GENERATE_PROMPT_TEMPLATE,
            title=title,
            task_type=task_type,
            points=points,
            script_context=script_context,
            media=media,
            references=references,
            source_text=source_text,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config,
            max_tokens=max_tokens,
        )

    async def import_gather_step(
        self,
        kind: str,
        kind_rules: str,
        title: str,
        description: str,
        file_tree: str,
        digests: str,
        media: str,
        references: str,
        steps: str,
        config: Optional[dict] = None,
    ):
        """One step of the agentic source gathering (JSON action)."""
        prompt = self._render_prompt(
            GATHER_PROMPT_TEMPLATE,
            kind=kind,
            kind_rules=kind_rules,
            title=title,
            description=description,
            file_tree=file_tree,
            digests=digests,
            media=media,
            references=references,
            steps=steps,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config
        )

    async def import_ref_extract_step(
        self,
        bib_text: str,
        known_refs: str,
        digests: str,
        steps: str,
        config: Optional[dict] = None,
    ):
        """One step of the agentic reference extraction (JSON action)."""
        prompt = self._render_prompt(
            REF_EXTRACT_PROMPT_TEMPLATE,
            bib_text=bib_text,
            known_refs=known_refs,
            digests=digests,
            steps=steps,
        )
        return await self._call_with_json(
            prompt, response_format={"type": "json_object"}, config=config
        )

    async def import_convert_chapter(
        self,
        chapter_title: str,
        other_chapters: str,
        image_map: str,
        source_text: str,
        references: str = "",
        config: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ):
        """Verbatim conversion of a chapter into script Markdown (one call).

        references: course bibliography (citation keys) as context.
        """
        prompt = self._render_prompt(
            CONVERT_CHAPTER_PROMPT_TEMPLATE,
            chapter_title=chapter_title,
            other_chapters=other_chapters,
            label_rules=LABEL_RULES_SCRIPT,
            image_map=image_map,
            references=references,
            script_format=SCRIPT_FORMAT_SPEC,
            source_text=source_text,
        )
        return await self._call_plain(prompt, config=config, max_tokens=max_tokens)

    async def import_chapter_summary(
        self,
        chapter_title: str,
        chapter_content: str,
        config: Optional[dict] = None,
    ):
        """Short internal summary of a generated script chapter."""
        prompt = self._render_prompt(
            CHAPTER_SUMMARY_PROMPT_TEMPLATE,
            chapter_title=chapter_title,
            chapter_content=chapter_content,
        )
        return await self._call_plain(prompt, config=config)

    async def import_describe_reference(
        self,
        entry_text: str,
        config: Optional[dict] = None,
    ):
        """Content/key-point description of an imported bibliography reference.

        Goal: the LLM in the course should be able to decide from the description
        WHEN this reference should be cited.
        """
        prompt = (
            "You maintain the scientific reference library of a course. "
            "Given is a bibliography reference:\n\n"
            f"{entry_text}\n\n"
            "Write a short description (1-3 sentences) of the content or key points "
            "of this reference, so that an LLM can decide from the description "
            "WHEN this reference should be cited. Use your knowledge of well-known "
            "works; if you do not know the work, derive the description conservatively from "
            "the title and context fields and note this in a short remark. "
            "Answer ONLY with the description text, without quotation marks or introduction."
        )
        return await self._call_plain(prompt, config=config)

    async def import_generate_slide_deck(
        self,
        chapter_title: str,
        other_context: str,
        script_labels: str,
        image_map: str,
        references: str,
        source_slides: str,
        source: str,
        config: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ):
        """Slide deck for a chapter (plain text in slide format).

        other_context: summaries of the other chapters/slide decks (consistency/cross-references).
        script_labels: labels of the script source chapters (reuse shared objects).
        image_map: imported media (original path → URL, with short description).
        references: course bibliography (citation keys for @cite: etc.).
        max_tokens: optional higher output budget (e.g. 1:1 decks with many slides).
        """
        prompt = self._render_prompt(
            SLIDE_DECK_PROMPT_TEMPLATE,
            chapter_title=chapter_title,
            other_context=other_context,
            label_rules=LABEL_RULES_SLIDES,
            script_labels=script_labels,
            image_map=image_map,
            references=references,
            source_slides=source_slides,
            slide_format=SLIDE_FORMAT_SPEC,
            source=source,
        )
        return await self._call_plain(prompt, config=config, max_tokens=max_tokens or SLIDES_MAX_TOKENS)

    async def import_deck_summary(
        self,
        deck_title: str,
        deck_content: str,
        config: Optional[dict] = None,
    ):
        """Short internal summary of a generated slide deck."""
        prompt = self._render_prompt(
            DECK_SUMMARY_PROMPT_TEMPLATE,
            deck_title=deck_title,
            deck_content=deck_content,
        )
        return await self._call_plain(prompt, config=config)

    async def import_transcribe_page_image(
        self,
        image_base64: str,
        mime_type: str,
        text_layer: str,
        page_no: int,
        page_count: int,
        pdf_images: list[dict],
        config: Optional[dict] = None,
    ):
        """M3: vision transcription of a PDF page (Markdown + image triage).

        pdf_images: M2 list [{idx, pfad, position, width_px, height_px}] —
        the LLM triages each image (import/applet/ignore, M3b schema) in the
        same call.
        Base64 is never logged (_call_with_json only logs the prompt).
        """
        image_list = "\n".join(
            f"{i}. idx={im.get('idx')} · position: {im.get('position') or 'unknown'} · "
            f"{im.get('width_px') or '?'}×{im.get('height_px') or '?'} px"
            for i, im in enumerate(pdf_images or [], 1)
        ) or "(no images on this page)"
        prompt = self._render_prompt(
            PAGE_TRANSCRIBE_PROMPT_TEMPLATE,
            page_no=page_no,
            page_count=page_count,
            text_layer=(text_layer or "(page has no text layer — transcribe from the image)").strip(),
            image_list=image_list,
        )
        return await self._call_with_json(
            prompt,
            response_format={"type": "json_object"},
            config=config,
            max_tokens=8000,
            images=[f"data:{mime_type};base64,{image_base64}"],
        )

    async def import_triage_image(
        self,
        image_base64: str,
        mime_type: str,
        file_name: str,
        context: str,
        config: Optional[dict] = None,
    ):
        """M3b: vision triage of ONE embedded graphic (1 call per unique
        image). Returns {"recommendation": import|applet|ignore, "title",
        "description", "reason"}.
        For "ignore" with transferable content, the complete image content
        (Markdown/LaTeX/Mermaid) is placed directly in the "description".

        Base64 is never logged (_call_with_json only logs the prompt).
        """
        prompt = self._render_prompt(
            IMAGE_TRIAGE_PROMPT_TEMPLATE,
            file_name=file_name or "lecture file",
            context=(context or "(no context available)").strip(),
        )
        return await self._call_with_json(
            prompt,
            response_format={"type": "json_object"},
            config=config,
            max_tokens=2000,
            images=[f"data:{mime_type};base64,{image_base64}"],
        )

    # ── Private call methods ───────────────────────────────────

    async def _call_plain(self, prompt: str, config: Optional[dict] = None, max_tokens: Optional[int] = None, system_prompt: Optional[str] = None):
        """Simple LLM call without JSON parser — returns raw text.

        Streamed: on timeout or error, the (partial) answer received so far
        is kept and logged in the debug log.

        If config is passed, a temporary client with this config is
        used (supports global_settings / course_settings resolver).
        max_tokens: optional upper limit for the answer length (otherwise model default).
        """
        max_retries = 2
        last_error = None
        client = self._get_client(config)
        model = config.get("model", self.model) if config else self.model
        timeout = config.get("timeout", self.timeout) if config else self.timeout
        url, model, is_public = self._effective_endpoint(config)
        label = _debug_caller_label()
        system_prompt = system_prompt or "You are a helpful tutor."
        total_ms = 0
        last_content = ""
        last_thinking = ""

        deadline = time.monotonic() + timeout

        for attempt in range(max_retries):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = _timeout_error(timeout)
                logger.warning(f"_call_plain total timeout")
                break

            # Collector lists over the whole attempt (incl. continuations):
            # on timeout/error the partial output is kept.
            attempt_content: list = []
            attempt_thinking: list = []
            chunk_parts: list = []

            try:
                start = time.time()

                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ]
                create_kwargs = {
                    "model": model,
                    "messages": messages,
                    "temperature": self.temperature,
                }
                if max_tokens is not None:
                    create_kwargs["max_tokens"] = max_tokens

                finish = await self._stream_completion(
                    client, create_kwargs, remaining, chunk_parts, attempt_thinking
                )
                attempt_content.extend(chunk_parts)

                # Output limit reached → continue at the break point (max.
                # LLM_MAX_CONTINUATIONS times): one prompt, output in pieces.
                n_cont = 0
                while finish == "length" and n_cont < LLM_MAX_CONTINUATIONS:
                    n_cont += 1
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    cont_kwargs = {
                        "model": model,
                        "messages": messages + [
                            {"role": "assistant", "content": "".join(attempt_content) or " "},
                            {"role": "user", "content": _CONTINUE_INSTRUCTION},
                        ],
                        "temperature": self.temperature,
                    }
                    if max_tokens is not None:
                        cont_kwargs["max_tokens"] = max_tokens
                    chunk_parts = []
                    finish = await self._stream_completion(
                        client, cont_kwargs, remaining, chunk_parts, attempt_thinking
                    )
                    chunk = "".join(chunk_parts)
                    # Overlap at the seam: the model sometimes repeats the
                    # previous final section — trim it.
                    attempt_content.extend(chunk[_overlap_len("".join(attempt_content), chunk):])
                    logger.info(f"_call_plain: continuation {n_cont} (+{len(chunk)} chars)")

                total_ms += round((time.time() - start) * 1000)
                content = "".join(attempt_content) or "(no answer)"
                last_content = content
                last_thinking = "".join(attempt_thinking)

                if finish == "length":
                    last_error = (
                        f"LLM answer still truncated after {n_cont} continuations "
                        f"(model output limit reached)."
                    )
                    logger.warning("_call_plain: answer truncated even after continuations")
                    break

                if config:
                    await client.close()

                record_llm_debug_entry(
                    label=label, model=model, url=url, is_public=is_public,
                    system_prompt=system_prompt, prompt=prompt,
                    response=content, thinking=last_thinking,
                    success=True, latency_ms=total_ms, attempts=attempt + 1,
                )
                return {
                    "success": True,
                    "data": {"model_solution": content.strip()},
                    "latency_ms": total_ms,
                    "raw_response": content,
                }

            except asyncio.TimeoutError:
                last_content = "".join(attempt_content + chunk_parts) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = _timeout_error(timeout, attempt_content + chunk_parts, attempt_thinking)
                logger.warning(f"_call_plain timeout (attempt {attempt+1}/{max_retries})")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

            except Exception as e:
                last_content = "".join(attempt_content + chunk_parts) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = str(e)
                logger.error(f"_call_plain error: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

        if config:
            await client.close()

        record_llm_debug_entry(
            label=label, model=model, url=url, is_public=is_public,
            system_prompt=system_prompt, prompt=prompt,
            response=last_content, thinking=last_thinking,
            success=False, error=last_error, latency_ms=total_ms, attempts=max_retries,
        )
        return {
            "success": False,
            "error": last_error,
            "data": {"model_solution": ""},
            "latency_ms": 0,
            "raw_response": last_content,
        }

    async def _call_with_json(self, prompt: str, response_format: Optional[dict] = None, config: Optional[dict] = None, max_tokens: Optional[int] = None, images: Optional[list[str]] = None, system_prompt: Optional[str] = None):
        """
        Generic LLM call with JSON response format.

        Streamed: on timeout or error, the (partial) answer received so far
        is kept and logged in the debug log.

        If config is passed, a temporary client with this config is
        used (supports global_settings / course_settings resolver).
        max_tokens: optional upper limit for the answer length (e.g. for large
        HTML generations), otherwise model default.
        images: optional data URLs (e.g. reference images) — passed as
        image_url content parts before the prompt text (multimodal).

        retry=2 on errors (rate limits, timeouts).
        """
        max_retries = 2
        last_error = None
        client = self._get_client(config)
        model = config.get("model", self.model) if config else self.model
        timeout = config.get("timeout", self.timeout) if config else self.timeout
        url, model, is_public = self._effective_endpoint(config)
        label = _debug_caller_label()
        # system_prompt: optionally uniform (prefix caching, s. services/llm_context.py)
        system_prompt = system_prompt or "You are a helpful tutor. Answer ONLY with valid JSON."
        total_ms = 0
        last_content = ""
        last_thinking = ""

        if images:
            user_content: object = [
                {"type": "image_url", "image_url": {"url": url}} for url in images
            ] + [{"type": "text", "text": prompt}]
        else:
            user_content = prompt

        create_kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": self.temperature,
        }
        if response_format is not None:
            create_kwargs["response_format"] = response_format
        if max_tokens is not None:
            create_kwargs["max_tokens"] = max_tokens

        deadline = time.monotonic() + timeout

        for attempt in range(max_retries):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = _timeout_error(timeout)
                logger.warning(f"_call_with_json total timeout")
                break

            # Collector lists over the whole attempt: on timeout/error the
            # partial output is kept here (debug log).
            attempt_content: list = []
            attempt_thinking: list = []

            try:
                start = time.time()

                finish = await self._stream_completion(
                    client, create_kwargs, remaining, attempt_content, attempt_thinking
                )

                elapsed = time.time() - start
                total_ms += round(elapsed * 1000)

                content = "".join(attempt_content)
                last_content = content
                last_thinking = "".join(attempt_thinking)
                if not content:
                    # Empty answer — with finish=length: max_tokens reached
                    last_error = (
                        "LLM answer was truncated (max_tokens)."
                        if finish == "length"
                        else "LLM returned no answer."
                    )
                    logger.warning(f"_call_with_json empty response (attempt {attempt+1}/{max_retries})")
                    continue

                try:
                    result = json.loads(content)#.replace('\\','\\\\'))
                except json.JSONDecodeError:
                    # Fallback: extract JSON from free text
                    result = self._extract_json(content)
                    if result is None:
                        last_error = "LLM returned no valid JSON"
                        logger.warning(f"_call_with_json JSON extraction failed (attempt {attempt+1}/{max_retries})")
                        continue

                if config:
                    await client.close()

                record_llm_debug_entry(
                    label=label, model=model, url=url, is_public=is_public,
                    system_prompt=system_prompt, prompt=prompt,
                    response=content, thinking=last_thinking,
                    success=True, latency_ms=total_ms, attempts=attempt + 1,
                )
                return {
                    "success": True,
                    "data": result,
                    "latency_ms": round(elapsed * 1000),
                    "raw_response": content,
                }

            except asyncio.TimeoutError:
                last_content = "".join(attempt_content) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = _timeout_error(timeout, attempt_content, attempt_thinking)
                logger.warning(f"_call_with_json timeout (attempt {attempt+1}/{max_retries})")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

            except Exception as e:
                last_content = "".join(attempt_content) or last_content
                last_thinking = "".join(attempt_thinking) or last_thinking
                last_error = str(e)
                logger.error(f"_call_with_json error: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))

        if config:
            await client.close()

        record_llm_debug_entry(
            label=label, model=model, url=url, is_public=is_public,
            system_prompt=system_prompt, prompt=prompt,
            response=last_content, thinking=last_thinking,
            success=False, error=last_error, latency_ms=total_ms, attempts=max_retries,
        )
        return {
            "success": False,
            "error": last_error,
            "data": {},
            "latency_ms": 0,
            "raw_response": last_content,
        }

    def _public_config(self, config: Optional[dict]) -> Optional[dict]:
        """Config for non-sensitive tasks (e.g. task/model solution generation).

        Uses the public endpoint (api_url_public), if configured.
        API key and model fall back per field to the private endpoint
        config. Without api_url_public the config is returned unchanged
        (same endpoint as for sensitive data).
        """
        if not config:
            return config
        if not config.get("api_url_public"):
            return config
        public = dict(config)
        public["api_url"] = config["api_url_public"]
        public["api_key"] = config.get("api_key_public") or config.get("api_key") or self.api_key
        public["model"] = config.get("model_public") or config.get("model") or self.model
        public["is_public"] = True  # explicitly marked (for the debug log)
        return public

    def _get_client(self, config: Optional[dict] = None) -> AsyncOpenAI:
        """Returns an OpenAI client.

        If config is passed, a temporary client with this config is
        created. Otherwise the persistent self.client is used.
        """
        if config:
            return AsyncOpenAI(
                base_url=config.get("api_url", self.api_url),
                api_key=config.get("api_key", self.api_key),
                timeout=config.get("timeout", self.timeout),
            )
        return self.client

    def _effective_endpoint(self, config: Optional[dict]) -> tuple[str, str, bool]:
        """Returns (url, model, is_public) of the effective endpoint for a call.

        is_public is only True if the config was explicitly switched to the public
        endpoint via _public_config() (or the import config) — not via
        URL comparison (with identical URLs all calls would otherwise be "public").
        """
        url = (config.get("api_url") if config else None) or self.api_url
        model = (config.get("model") if config else None) or self.model
        is_public = bool(config and config.get("is_public"))
        return url, model, is_public

    @staticmethod
    def _extract_json(text: str) -> Optional[dict]:
        """Tries to extract JSON from free text.

        Checks for ```json code blocks first, then for { } patterns.
        Returns None if no valid JSON was found.
        """
        # First try to extract from ```json ... ``` code blocks
        json_block = None
        cb_start = text.find("```json")
        if cb_start >= 0:
            cb_start = text.find("{", cb_start)
            cb_end = text.rfind("}")
            if cb_start >= 0 and cb_end > cb_start:
                json_block = text[cb_start:cb_end + 1]

        # Also try raw { } extraction
        raw_start = text.find("{")
        raw_end = text.rfind("}") + 1
        raw_block = None
        if raw_start >= 0 and raw_end > raw_start:
            raw_block = text[raw_start:raw_end]

        # Try code block first, then raw
        for block in (json_block, raw_block):
            if block:
                try:
                    return json.loads(block)
                except json.JSONDecodeError:
                    continue
        return None
