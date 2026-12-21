"""
Grading service: coordination between LLM and feedback storage.

Orchestrates the complete grading workflow:
1. Workspace tasks -> fresh one-shot container (tests)
2. LLM grades (text: directly, workspace: with test output)
3. Store feedback + points in DB
4. Return result to the frontend
"""

import asyncio
import json
import re
import time
from datetime import datetime
from typing import Optional
from sqlmodel import Session, select

from config import LLM_TIMEOUT
from services.settings_resolver import get_effective_llm_config
from database.models import (
    Task, Submission, Feedback, FeedbackSource,
    SubmissionStatus, WorkspaceRun, WorkspaceRunStatus,
)
from services.llm_service import LLMService
from services.i18n import tr


def max_grading_seconds(task: Task, llm_timeout: Optional[int] = None) -> int:
    """Maximum time frame (seconds) for an LLM grading — covers the
    server-side worst case, so that frontend polling only gives up
    afterwards (giving up earlier allowed resubmissions alongside the still
    running grading job → parallel LLM calls → pileup/timeouts).

    Text/upload: LLM call with deadline LLM_TIMEOUT.
    Workspace: plus test run (max. 2 scripts of workspace_timeout each).
    + 60 s buffer (workspace setup, DB, retry pauses).
    """
    total = llm_timeout if llm_timeout is not None else LLM_TIMEOUT
    if task.task_type.value == "workspace":
        total += 2 * (int(task.workspace_timeout or 900))
    return total + 60


class GradingError(RuntimeError):
    """LLM grading failed (e.g. timeout). The caller
    (e.g. _run_grading_background) catches this and discards the
    submission so that it does not count as an attempt."""


class GradingService:
    """
    Coordinates the complete grading workflow.

    Usage:
        grading = GradingService()
        result = await grading.grade_submission(task, submission, session)
    """

    def __init__(self):
        self.llm = LLMService()

    @staticmethod
    def _require_success(llm_result: dict) -> dict:
        """Returns the parsed LLM JSON. If the LLM call returns
        success=False (timeout/error), GradingError is raised —
        otherwise a timeout would be silently stored as a 0-point grade
        with "No feedback generated." and count as an attempt."""
        if not llm_result.get("success"):
            raise GradingError(tr(
                "LLM grading failed: {error}",
                error=llm_result.get('error') or tr("unknown error")))
        return llm_result.get("data") or {}

    @staticmethod
    def _previous_feedback_text(task: Task, submission: Submission, session: Session) -> str:
        """Per-student context for the grading prompt: attempt info (hints vs.
        full explanation) + LLM feedback on earlier attempts (consistency)."""
        n = submission.attempt_number
        if not task.max_attempts:
            attempts = f"ATTEMPT: #{n} (unlimited attempts, further attempts remain)"
        elif n >= task.max_attempts:
            attempts = f"ATTEMPT: #{n} of {task.max_attempts} (this is the LAST attempt)"
        else:
            attempts = f"ATTEMPT: #{n} of {task.max_attempts} (further attempts remain)"
        prev = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == submission.student_id)
            .where(Submission.id != submission.id)
            .where(Submission.attempt_number < submission.attempt_number)
            .order_by(Submission.attempt_number.asc())  # type: ignore[attr-defined]
        ).all()
        lines = []
        for sub in prev:
            for fb in sub.feedback_list:
                if fb.source == FeedbackSource.LLM and fb.comment.strip():
                    lines.append(f"Attempt #{sub.attempt_number}: {fb.comment}")
        if not lines:
            return attempts
        return attempts + "\n\nFEEDBACK ON EARLIER ATTEMPTS:\n" + "\n\n".join(lines)

    def get_llm_config(self, task: Task, session: Session) -> dict:
        """Liest LLM-Config via Resolver (course > global > .env > default)."""
        cfg = get_effective_llm_config(session, task.course_id)
        return {
            "api_url": cfg["api_url"],
            "api_key": cfg["api_key"],
            "model": cfg["model"],
            "grading_prompt": cfg["grading_prompt"],
        }

    async def grade_submission(
        self,
        task: Task,
        submission: Submission,
        session: Session,
        custom_prompt: Optional[str] = None,
    ) -> dict:
        """
        Grades a submission.

        Returns:
            {
                "points": float,
                "max_points": int,
                "feedback": Feedback,   # Feedback object (DB)
                "comment": str,         # The feedback text as a string (for the frontend)
            }
        """
        if task.task_type.value == "workspace":
            result = await self._grade_workspace(task, submission, session, custom_prompt)
        elif task.task_type.value == "upload":
            result = await self._grade_upload(task, submission, session, custom_prompt)
        else:
            result = await self._grade_text(task, submission, session, custom_prompt)

        # Status updaten
        submission.status = SubmissionStatus.GRADED
        session.add(submission)
        session.commit()
        session.refresh(submission)

        return result

    async def _grade_text(
        self, task: Task, submission: Submission, session: Session,
        custom_prompt: Optional[str] = None,
    ) -> dict:
        """LLM korrigiert Textaufgabe."""
        llm_cfg = self.get_llm_config(task, session)
        data = self._require_success(await self.llm.grade_text_task(
            task_description=task.description,
            model_solution=task.model_solution or "(No model solution provided — grade independently)",
            student_solution=submission.solution,
            max_points=task.max_points,
            text_template=task.text_template,
            custom_prompt=custom_prompt,
            previous_feedback=self._previous_feedback_text(task, submission, session),
            config=llm_cfg,
        ))
        points = float(data.get("points", 0))
        comment = data.get("feedback", tr("No feedback generated."))

        feedback = Feedback(
            submission_id=submission.id,
            source=FeedbackSource.LLM,
            points_earned=points,
            comment=comment,
        )
        session.add(feedback)
        session.commit()
        session.refresh(feedback)

        return {
            "points": points,
            "max_points": task.max_points,
            "feedback": feedback,
            "comment": comment,
        }

    # ──────────────────────────────────────────────────────────────
    # WORKSPACE-AUFGABEN (frischer Einweg-Container + LLM)
    # ──────────────────────────────────────────────────────────────

    async def _grade_workspace(
        self, task: Task, submission: Submission, session: Session,
        custom_prompt: Optional[str] = None,
    ) -> dict:
        """
        Workspace task: 1) set up a one-shot container with the student snapshot +
        hidden files and run the test scripts
        (public test.sh + hidden judge .test_private.sh,
        each if present),
        2) LLM grades (files + test output).
        Without test scripts: grading WITHOUT test output.
        """
        from services.workspace_service import (
            workspace_service, TEST_SCRIPT, ensure_fresh_workspace)
        from services.compute_client import ComputeAgentError, ComputeAgentUnavailable

        judge = workspace_service.judge_script_path(session, task)
        # Test run steps: public test.sh (convention, if
        # present) + private judge — both outputs go to the LLM.
        task_file_paths = {
            f.path for f in workspace_service.task_files(session, task)}
        steps: list[tuple[str, str]] = []
        if TEST_SCRIPT in task_file_paths:
            steps.append((TEST_SCRIPT, f"bash {TEST_SCRIPT}"))
        if judge:
            steps.append((judge, f"bash {judge}"))
        default_timeout = int(task.workspace_timeout or 900)

        agent = workspace_service.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(
                tr("No compute agent available for grading"))
        client = workspace_service.client_for(agent)
        key = workspace_service.grading_key(task, submission.id)

        # Run history: WorkspaceRun row (tutor sees the grading run in the review)
        from services.workspace_service import MAX_LOG_CHARS
        run = WorkspaceRun(
            run_id=f"grade-{submission.id}-{int(time.time() * 1000)}",
            task_id=task.id,
            student_id=submission.student_id,
            submission_id=submission.id,
            command="; ".join(cmd for _, cmd in steps),
            started_at=datetime.now(),
            status=WorkspaceRunStatus.RUNNING,
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        run_finalized = False

        def _finalize_run(status: WorkspaceRunStatus, exit_code: int | None = None,
                          stdout: str = "", stderr: str = "") -> None:
            nonlocal run_finalized
            if run_finalized:
                return
            run.status = status
            run.exit_code = exit_code
            if stdout:
                run.stdout = stdout[-MAX_LOG_CHARS:]
            if stderr:
                run.stderr = stderr[-MAX_LOG_CHARS:]
            run.finished_at = datetime.now()
            session.add(run)
            session.commit()
            run_finalized = True

        test_output = ""
        try:
            # One-shot workspace: student snapshot + hidden files (fresh
            # from disk), guaranteed fresh volume (old leftovers
            # would silently overwrite the snapshot).
            starter = workspace_service.grading_starter_files(
                session, task, submission)
            folders = workspace_service.materialize_folders(
                session, task, include_hidden=True)
            spec_for_agent = workspace_service.workspace_spec_for_agent(
                session, task, agent)
            await asyncio.to_thread(
                ensure_fresh_workspace, client, key, spec_for_agent,
                starter, folders)

            sections = []
            raw_out: list[str] = []
            raw_err: list[str] = []
            exit_code: int | None = None
            timed_out = False
            for label, cmd in steps:
                result = await asyncio.to_thread(
                    client.exec_sync, key, cmd, default_timeout)
                sections.append(self._format_workspace_run(result, label))
                raw_out.append(f"── {label} ──\n{result.get('stdout') or ''}")
                err = result.get("stderr") or ""
                if err:
                    raw_err.append(f"── {label} (stderr) ──\n{err}")
                exit_code = result.get("exit_code")
                timed_out = timed_out or bool(result.get("timed_out"))
            if steps:
                test_output = "\n\n".join(sections)
                _finalize_run(
                    WorkspaceRunStatus.TIMEOUT if timed_out
                    else WorkspaceRunStatus.DONE,
                    exit_code,
                    "\n\n".join(raw_out),
                    "\n\n".join(raw_err),
                )
            else:
                test_output = "(No test scripts provided — grading without test output)"
                _finalize_run(WorkspaceRunStatus.DONE, 0)
        except Exception as e:  # noqa: BLE001 — Run-Row finalisieren, Fehler weiterwerfen
            if not run_finalized:
                try:
                    _finalize_run(
                        WorkspaceRunStatus.KILLED,
                        stderr=tr("[grading] Error during verify run: {error}", error=e),
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            try:
                await asyncio.to_thread(client.delete_workspace, key)
            except ComputeAgentError:
                pass

        ctx = workspace_service.grade_context(session, task, submission)

        llm_cfg = self.get_llm_config(task, session)
        data = self._require_success(await self.llm.grade_workspace_task(
            task_description=task.description,
            private_files=self._format_files(ctx.get("private_files") or {}) or
                               "(No private files provided — grade independently)",
            student_files=self._format_files(ctx.get("student_files") or {}),
            test_results=test_output,
            max_points=task.max_points,
            custom_prompt=custom_prompt,
            previous_feedback=self._previous_feedback_text(task, submission, session),
            config=llm_cfg,
        ))
        points = float(data.get("points", 0))
        comment = data.get("feedback", tr("No feedback generated."))

        feedback = Feedback(
            submission_id=submission.id,
            source=FeedbackSource.LLM,
            points_earned=points,
            comment=comment,
        )
        session.add(feedback)
        session.commit()
        session.refresh(feedback)

        return {
            "points": points,
            "max_points": task.max_points,
            "feedback": feedback,
            "comment": comment,
        }

    async def _grade_upload(
        self, task: Task, submission: Submission, session: Session,
        custom_prompt: Optional[str] = None,
    ) -> dict:
        """Upload task: LLM grades sample solution (+ files) +
        uploaded student files (binaries/oversized ones filtered out,
        Jupyter outputs stripped — see upload_service.collect_upload_texts)."""
        from services import upload_service

        student_path = upload_service.submission_upload_file(
            submission.id, submission.upload_file)
        student_files = (
            upload_service.collect_upload_texts(student_path)
            if student_path else {})
        model_path = upload_service.task_upload_file(
            task.id, task.upload_solution_file)
        model_files = (
            upload_service.collect_upload_texts(model_path) if model_path else {})

        llm_cfg = self.get_llm_config(task, session)
        data = self._require_success(await self.llm.grade_upload_task(
            task_description=task.description,
            model_solution=task.model_solution or "(No model solution provided — grade independently)",
            model_solution_files=self._format_files(model_files) or
                                  "(No model solution files provided)",
            student_files=self._format_files(student_files) or
                           "(No readable files submitted)",
            max_points=task.max_points,
            custom_prompt=custom_prompt,
            previous_feedback=self._previous_feedback_text(task, submission, session),
            config=llm_cfg,
        ))
        points = float(data.get("points", 0))
        comment = data.get("feedback", tr("No feedback generated."))

        feedback = Feedback(
            submission_id=submission.id,
            source=FeedbackSource.LLM,
            points_earned=points,
            comment=comment,
        )
        session.add(feedback)
        session.commit()
        session.refresh(feedback)

        return {
            "points": points,
            "max_points": task.max_points,
            "feedback": feedback,
            "comment": comment,
        }

    @staticmethod
    def _format_files(files: dict[str, str]) -> str:
        """File directory (path → text) for the LLM prompt."""
        if not files:
            return "(No files provided)"
        parts = []
        for name in sorted(files):
            parts.append(f"=== {name} ===\n{files[name]}")
        return "\n\n".join(parts)

    @staticmethod
    def _format_workspace_run(result: dict, label: str = "") -> str:
        """Test run (agent exec) as readable text for the LLM."""
        lines = []
        if label:
            lines.append(f"── {label} ──")
        if result.get("timed_out"):
            lines.append("⏰ TIMEOUT: Zeitlimit des Testlaufs ueberschritten")
        else:
            lines.append(f"Exit-Code: {result.get('exit_code')}")
        stdout = str(result.get("stdout") or "").strip()
        stderr = str(result.get("stderr") or "").strip()
        if stdout:
            lines.append(f"--- stdout ---\n{stdout[-20000:]}")
        if stderr:
            lines.append(f"--- stderr ---\n{stderr[-20000:]}")
        return "\n".join(lines) if lines else "(Kein Output)"


        return "\n".join(lines)