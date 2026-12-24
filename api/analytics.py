"""
Analytics endpoints (admin): usage data from the in-house
page-view tracking (services/analytics.py, table page_views).

Roles: administrator (global)
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from database.models import CourseRole, User
from services import analytics
from services.auth_service import require_course_access, require_global_admin

router = APIRouter(prefix="/api/admin/analytics", tags=["Analytics"])


@router.get("/overview")
async def overview(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """DAU series (per day in the window) + KPIs for the dashboard."""
    dau = analytics.daily_active_users(days)
    return {
        "days": days,
        "dau": dau,
        "dau_avg": round(sum(d["count"] for d in dau) / days, 1) if days else 0,
        "dau_today": dau[-1]["count"] if dau else 0,
        "mau_30": analytics.count_active_users(30),
        "active_last7": analytics.count_active_users(7),
        "total_views": analytics.count_views(days),
        "users_by_weekday": analytics.avg_users_by_weekday(days),
        "users_by_hour": analytics.avg_users_by_hour(days),
    }


@router.get("/top-pages")
async def top_pages(
    days: int = Query(30, ge=1, le=365),
    course_id: Optional[int] = Query(None),
    user: User = Depends(require_global_admin()),
):
    """Most popular page types, optionally limited to one course."""
    return analytics.top_pages(days, course_id=course_id)


@router.get("/top-courses")
async def top_courses(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Most popular courses in the window."""
    return analytics.top_courses(days)


@router.get("/top-users")
async def top_users(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Most active users in the window."""
    return analytics.top_users(days)


@router.get("/recent")
async def recent(
    limit: int = Query(100, ge=10, le=500),
    user: User = Depends(require_global_admin()),
):
    """Latest page views of all users (who-when-what)."""
    return analytics.recent_views(limit)


@router.get("/feedback")
async def feedback(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Feedback-Performance: Einreichungen, KI-/Menschen-Korrektur,
    Ø performance per attempt, AI vs. human (bias + spread)."""
    return analytics.feedback_performance(days)


@router.get("/hints")
async def hint_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Socratic hints: KPIs, daily series, top tasks."""
    return analytics.hint_usage(days)


@router.get("/script-questions")
async def script_question_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Script questions: KPIs, daily series, top chapters."""
    return analytics.script_question_usage(days)


@router.get("/script-notes")
async def script_note_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Private notes/highlights: aggregated numbers only."""
    return analytics.script_note_usage(days)


@router.get("/gallery")
async def gallery_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """Content Gallery: views, shares, imports, likes, top media."""
    return analytics.gallery_usage(days)


@router.get("/mcp")
async def mcp_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """MCP usage (ChatGPT & co.): KPIs, top tools, top clients."""
    return analytics.mcp_usage(days)


@router.get("/dm")
async def dm_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """DM usage: KPIs, daily series, chat-size histogram."""
    return analytics.dm_usage(days)


@router.get("/ai-chat")
async def ai_chat_usage(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(require_global_admin()),
):
    """AI assistant (AI chat): KPIs, questions per day, top tools."""
    return analytics.ai_chat_usage(days)


@router.get("/handwriting")
async def handwriting_usage_endpoint(
    days: int = Query(30, ge=1, le=365),
    course_id: Optional[int] = Query(None),
    user: User = Depends(require_global_admin()),
):
    """Handwriting-→-LaTeX usage: KPIs + adoption (accompanying research)."""
    return analytics.handwriting_usage(days, course_id=course_id)


@router.get("/mcp/recent")
async def mcp_recent(
    limit: int = Query(100, ge=10, le=500),
    user: User = Depends(require_global_admin()),
):
    """Neueste MCP-Tool-Calls (Wer-Wann-Was)."""
    return analytics.mcp_recent(limit)


@router.get("/users/{user_id}/views")
async def user_views(
    user_id: int,
    limit: int = Query(200, ge=10, le=500),
    user: User = Depends(require_global_admin()),
):
    """Page view history of a single user."""
    return analytics.recent_views(limit, user_id=user_id)


# ═══ Course analytics (PROF/TUTOR/Admin — course settings) ══════

course_router = APIRouter(prefix="/api/courses/{course_id}/analytics", tags=["Analytics"])


@course_router.get("")
async def course_overview(
    days: int = Query(30, ge=1, le=365),
    user_and_course: tuple[User, int] = Depends(
        require_course_access(CourseRole.PROF, CourseRole.TUTOR)
    ),
):
    """Slimmed-down analytics for one course: DAU KPIs + series + feedback performance."""
    _user, course_id = user_and_course
    dau = analytics.daily_active_users(days, course_id=course_id)
    return {
        "days": days,
        "dau": dau,
        "dau_avg": round(sum(d["count"] for d in dau) / days, 1) if days else 0,
        "dau_today": dau[-1]["count"] if dau else 0,
        "mau_30": analytics.count_active_users(30, course_id=course_id),
        "active_last7": analytics.count_active_users(7, course_id=course_id),
        "total_views": analytics.count_views(days, course_id=course_id),
        "feedback": analytics.feedback_performance(days, course_id=course_id),
        "hints": analytics.hint_usage(days, course_id=course_id),
        "script_questions": analytics.script_question_usage(days, course_id=course_id),
        "handwriting": analytics.handwriting_usage(days, course_id=course_id),
        "file_downloads": analytics.file_downloads(days, course_id),
    }
