"""
Shared multi-keyword filter logic.

Used for all filters over whitespace-separated terms —
task titles (task list student/tutor, points overview,
live dashboard, Excel export, reports) and student annotations
(points overview, Excel export, reports). This keeps the semantics
identical across all views.
"""

def multi_keyword_matches(text: str | None, filter_text: str) -> bool:
    """True if all whitespace-separated terms of the filter occur in
    `text` (AND combination, case-insensitive).

    A term matches if it occurs as a substring anywhere in `text`.
    So "ÜG" also matches "ÜG1"/"ÜG-1", "Blatt rek" also matches
    "Blatt 4: Rekursion" — and "1" also matches "Jahrgang 2001".
    An empty filter matches everything.
    """
    terms = [t.casefold() for t in filter_text.split()]
    if not terms:
        return True
    if not text:
        return False
    text_cf = text.casefold()
    return all(term in text_cf for term in terms)


def parse_type_filter(raw: str) -> list[str]:
    """Parse the task type filter: comma-separated list (OR) —
    'workspace' → ['workspace'], 'text,mc' → ['text', 'mc'], '' → [].
    """
    return [t.strip() for t in raw.split(",") if t.strip()]


def task_matches_challenge(task, filter_text: str, type_filter: str) -> bool:
    """Does `task` match the challenge filter? (AND: title search + types,
    same semantics as the task list filters.)"""
    if not multi_keyword_matches(task.title, filter_text):
        return False
    type_values = parse_type_filter(type_filter)
    return not type_values or task.task_type.value in type_values
