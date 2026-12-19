"""
Multiple-choice tasks (task_type=mc): central logic.

mc_data structure (JSON on Task.mc_data):
{
  "penalty_enabled": bool,
  "shuffle_options": bool,   # Default true (missing key = on): the
                             # answer options are reshuffled in the student
                             # view on every page load
  "questions": [
    {
      "question": "Question text (Markdown/LaTeX)",
      "points": 5,
      "multi_select": false,
      "options": [
        {"text": "...", "correct": true,  "feedback": "..."},
        {"text": "...", "correct": false, "feedback": "...",
         "feedback_wrong": "..."}   # only relevant for multi_select=true
      ]
    }
  ]
}

Shuffle (shuffle_options, default true):
- student_view() returns the option texts in a random
  permutation, reshuffled on EVERY page load (fairer and
  better learning effect when the task is solved a second time
  later; anti-cheating).
- Each question gets a key "order" for this: the original indices of the
  options in display order. On submit the frontend sends the ORIGINAL
  indices (value from order); grade_mc() stays unchanged.
- tutor_view() ALWAYS keeps the original order. Comment/summary
  reference options by a text excerpt — the system uses no
  letters/indices in displays, because the student view is shuffled
  and unlabeled.

Feedback is OPTIONAL: if the field is empty, the system simply shows
"Correct" (correctly answered option) or "Wrong"
(wrongly answered option).
- multi_select=false (radio): one "feedback" field per option — shown
  when the student selects the option (correct or wrong).
- multi_select=true (checkbox): two fields per option:
  - "feedback":        answered correctly (status tp or tn)
  - "feedback_wrong":  answered wrongly   (status fp or fn)

Scoring (server-side, synchronous on submit — no LLM grading):
- Binary per question: selected option set == correct set → full
  points of the question, otherwise wrong.
- penalty_enabled: wrong → −points of the question (instead of 0).
- Total = max(0, sum) — never negative.
"""

from __future__ import annotations

import json
import random
from typing import Optional
from services.i18n import tr

# Option status in the grading result:
#   tp: correct & selected        → green feedback
#   fp: wrong & selected          → red feedback (false positive)
#   fn: correct & NOT selected    → orange feedback (false negative)
#   tn: wrong & NOT selected      → dimmed feedback
OPTION_STATUS = ("tp", "fp", "fn", "tn")


class McValidationError(ValueError):
    """mc_data is structurally invalid (with an understandable message)."""


# ──────────────────────────────────────────────────────────────
# Parsing & Validierung
# ──────────────────────────────────────────────────────────────

def parse_mc_data(raw: Optional[str]) -> dict:
    """mc_data (JSON string) to dict; raises McValidationError if invalid."""
    if not raw or not str(raw).strip():
        raise McValidationError(tr("No multiple-choice questions defined."))
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise McValidationError(tr("mc_data is not valid JSON ({error}).", error=e))
    if not isinstance(data, dict):
        raise McValidationError(tr("mc_data must be a JSON object."))
    validate_mc_data(data)
    return data


def validate_mc_data(data: dict) -> None:
    """Validate structure; raises McValidationError with the reason."""
    questions = data.get("questions")
    if not isinstance(questions, list) or not questions:
        raise McValidationError(tr("At least one question required."))

    data.setdefault("penalty_enabled", False)
    if not isinstance(data["penalty_enabled"], bool):
        raise McValidationError(tr("penalty_enabled must be true/false."))

    data.setdefault("shuffle_options", True)
    if not isinstance(data["shuffle_options"], bool):
        raise McValidationError(tr("shuffle_options must be true/false."))

    for qi, q in enumerate(questions):
        label = tr("Question {n}", n=qi + 1)
        if not isinstance(q, dict):
            raise McValidationError(tr("{label}: invalid structure.", label=label))

        # Question text is optional — intermediate states may stay empty
        # (like the feedback fields, only stripped and stored).
        q["question"] = (q.get("question") or "").strip()

        try:
            points = int(q.get("points", 0))
        except (TypeError, ValueError):
            raise McValidationError(tr("{label}: points must be an integer.", label=label))
        if points < 0:
            raise McValidationError(tr("{label}: points must not be negative.", label=label))
        q["points"] = points

        multi = bool(q.get("multi_select", False))
        q["multi_select"] = multi

        options = q.get("options")
        if not isinstance(options, list) or len(options) < 2:
            raise McValidationError(tr("{label}: at least 2 answer options required.", label=label))
        if len(options) > 8:
            raise McValidationError(tr("{label}: at most 8 answer options.", label=label))

        n_correct = 0
        for oi, opt in enumerate(options):
            olabel = tr("{label}, option {n}", label=label, n=oi + 1)
            if not isinstance(opt, dict):
                raise McValidationError(tr("{label}: invalid structure.", label=olabel))
            # Answer text is optional — intermediate states may stay empty.
            opt["text"] = (opt.get("text") or "").strip()
            # Feedback is optional — if the field is empty, the display
            # shows the system default ("Correct"/"Wrong"). feedback_wrong
            # is used for wrongly answered options (fp/fn) in
            # multiple-choice questions.
            opt["feedback"] = (opt.get("feedback") or "").strip()
            opt["feedback_wrong"] = (opt.get("feedback_wrong") or "").strip()
            correct = bool(opt.get("correct", False))
            opt["correct"] = correct
            n_correct += correct

        if multi:
            if n_correct < 1:
                raise McValidationError(tr("{label}: at least one correct answer required.", label=label))
            if n_correct == len(options):
                raise McValidationError(tr("{label}: at least one WRONG answer required.", label=label))
        else:
            if n_correct != 1:
                raise McValidationError(tr(
                    "{label}: exactly ONE correct answer required ({n} given) "
                    "— or enable “multiple answers possible”.",
                    label=label, n=n_correct))


def mc_total_points(data: dict) -> int:
    return sum(int(q.get("points", 0)) for q in data.get("questions", []))


# ──────────────────────────────────────────────────────────────
# Ansichten
# ──────────────────────────────────────────────────────────────

def student_view(data: dict, task_id: Optional[int] = None,
                 user_id: Optional[int] = None) -> dict:
    """Sanitized view for students: NO correct flag, NO feedback.

    Sent into the student template context and into student-reachable
    API responses — the student must not be able to infer the solution
    before submitting.

    With shuffle_options (default true) AND a given task_id/user_id,
    the option texts per question are returned in a random permutation,
    reshuffled on EVERY page load (system RNG, no fixed seed: fairer
    and better learning effect on repetitions,
    anti-cheating).
    "order" contains the original indices in display order; the
    frontend sends the original indices on submit, grade_mc() stays
    unchanged. Without task_id/user_id = original order.
    """
    questions = []
    for qi, q in enumerate(data["questions"]):
        n = len(q["options"])
        if data.get("shuffle_options", True) and task_id is not None \
                and user_id is not None and n > 1:
            order = list(range(n))
            random.shuffle(order)  # system RNG: reshuffled on every call
        else:
            order = list(range(n))
        questions.append({
            "question": q["question"],
            "points": q["points"],
            "multi_select": q["multi_select"],
            "options": [q["options"][i]["text"] for i in order],
            "order": order,
        })
    return {
        "penalty_enabled": data.get("penalty_enabled", False),
        "questions": questions,
    }


def tutor_view(data: dict) -> dict:
    """Full view for tutors (correct flags + feedback).

    ALWAYS in original order (no shuffle) — the question editor and
    the submission review rely on the original indices/letters.
    """
    return {
        "penalty_enabled": data.get("penalty_enabled", False),
        "shuffle_options": data.get("shuffle_options", True),
        "questions": [
            {
                "question": q["question"],
                "points": q["points"],
                "multi_select": q["multi_select"],
                "options": [
                    {"text": opt["text"], "correct": opt["correct"],
                     "feedback": opt.get("feedback", ""),
                     "feedback_wrong": opt.get("feedback_wrong", "")}
                    for opt in q["options"]
                ],
            }
            for q in data["questions"]
        ],
    }


# ──────────────────────────────────────────────────────────────
# Grading (synchron, serverseitig)
# ──────────────────────────────────────────────────────────────

def _option_snippet(text: str, limit: int = 40) -> str:
    """Short text excerpt of an option for the summary.

    The displays use no letters/indices (student view is shuffled
    and unlabeled) — so the option text itself is referenced
    (shortened, whitespace collapsed).
    """
    flat = " ".join((text or "").split())
    if len(flat) > limit:
        flat = flat[:limit].rstrip() + "…"
    return f"„{flat}“"


def grade_mc(data: dict, answers: list) -> dict:
    """Grades the student answers against mc_data.

    answers: list per question of the selected option indices,
    e.g. [[0], [1, 3]] (single: always exactly one element,
    multi: at least one).

    Raises McValidationError on inconsistent answers.
    Returns: {total, total_max, penalty_enabled, summary,
               questions: [question details incl. option statuses]}
    """
    questions = data["questions"]
    penalty = data.get("penalty_enabled", False)

    if not isinstance(answers, list) or len(answers) != len(questions):
        raise McValidationError(tr(
            "Number of answers does not match ({n} of {m} questions).",
            n=len(answers) if isinstance(answers, list) else 0, m=len(questions)))

    total = 0
    total_max = 0
    q_results = []

    for qi, (q, sel) in enumerate(zip(questions, answers)):
        n_opts = len(q["options"])
        if not isinstance(sel, list) or not sel:
            raise McValidationError(tr("Question {n}: at least one answer required.", n=qi + 1))
        try:
            sel_set = {int(i) for i in sel}
        except (TypeError, ValueError):
            raise McValidationError(tr("Question {n}: invalid answer indices.", n=qi + 1))
        if any(i < 0 or i >= n_opts for i in sel_set):
            raise McValidationError(tr("Question {n}: invalid option index.", n=qi + 1))
        if len(sel_set) != len(sel):
            raise McValidationError(tr("Question {n}: duplicate selection.", n=qi + 1))

        correct_set = {
            i for i, opt in enumerate(q["options"]) if opt["correct"]
        }
        points = q["points"]
        is_correct = sel_set == correct_set

        if is_correct:
            earned = points
        else:
            earned = -points if penalty else 0
        total += earned
        total_max += points

        options_detail = []
        for oi, opt in enumerate(q["options"]):
            selected = oi in sel_set
            correct = opt["correct"]
            if selected and correct:
                status = "tp"
            elif selected:
                status = "fp"
            elif correct:
                status = "fn"
            else:
                status = "tn"
            # Feedback resolution per question type (empty field → "", then
            # the display shows the system default "Correct"/"Wrong"):
            # - Multi-select: answered correctly (tp/tn) →
            #   "feedback", answered wrongly (fp/fn) → "feedback_wrong".
            # - Single choice: only the selected option shows its feedback.
            if q["multi_select"]:
                fb = (opt.get("feedback", "") if status in ("tp", "tn")
                      else opt.get("feedback_wrong", ""))
            else:
                fb = opt.get("feedback", "") if selected else ""
            options_detail.append({
                "index": oi,
                "text": opt["text"],
                "correct": correct,
                "selected": selected,
                "status": status,
                "feedback": fb,
            })

        q_results.append({
            "index": qi,
            "correct": is_correct,
            "points": points,
            "earned": earned,
            "multi_select": q["multi_select"],
            "selected": sorted(sel_set),
            "options": options_detail,
        })

    final_total = max(0, total)

    # Short summary for Submission.solution (history/export)
    summary = " | ".join(
        f"Frage {qi + 1}: "
        + ", ".join(_option_snippet(questions[qi]["options"][i]["text"])
                   for i in r["selected"])
        + f" ({'✓' if r['correct'] else '✗'})"
        for qi, r in enumerate(q_results)
    )

    return {
        "total": float(final_total),
        "total_max": float(total_max),
        "penalty_enabled": penalty,
        "summary": summary,
        "questions": q_results,
    }


def mc_report_summary(mc_result: dict) -> list[str]:
    """Compact text summary of an MC result (grade_mc return value)
    for LLM reports: one line per question with status and points; if wrong,
    additionally the selected or correct options (shortened) and the
    stored feedback for the wrongly answered options (fp/fn).

    Passed ONLY by the report generators to the LLM — the
    Feedback.comment stays empty, the feedback UI does not show it."""
    lines = []
    questions = mc_result.get("questions") or []
    for r in questions:
        mark = "✓" if r["correct"] else "✗"
        line = (f"[MC] Frage {r['index'] + 1}/{len(questions)}: {mark} "
                f"({int(r['earned'])}/{int(r['points'])} P.)")
        if not r["correct"]:
            options = r.get("options") or []
            selected = [_option_snippet(o["text"]) for o in options if o["selected"]]
            correct = [_option_snippet(o["text"]) for o in options if o["correct"]]
            if selected:
                line += f" — gewählt: {', '.join(selected)}"
            if correct:
                line += f"; richtig war: {', '.join(correct)}"
            fbs = [o.get("feedback", "") for o in options
                   if o["status"] in ("fp", "fn") and o.get("feedback")]
            if fbs:
                line += "; Feedback: " + " | ".join(f[:120] for f in fbs[:4])
        lines.append(line)
    return lines


def parse_student_answers(mc_answers: Optional[str]) -> Optional[list]:
    """Read structured MC answers from Submission.mc_answers.

    Format: "mc:v1:<json>" (e.g. mc:v1:[[0],[1,3]]).
    Returns None if there is no MC answer payload.
    """
    if not mc_answers or not mc_answers.startswith("mc:v1:"):
        return None
    try:
        parsed = json.loads(mc_answers[len("mc:v1:"):])
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, list) else None
