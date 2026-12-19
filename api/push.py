"""
Web push subscriptions (M3): store browser subscriptions (PushManager)
so that in-app notifications can also be delivered as browser push
when no AICampus tab is open (sending: services/notifications.py
via pywebpush/FCM, VAPID keys from .env).

- GET  /api/push/status        → feature active? + public VAPID key
- POST /api/push/subscribe     → store/update subscription
                                 (dedupe key: endpoint, one per device)
- POST /api/push/unsubscribe   → delete subscription (permission revoked)
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session, select

from config import VAPID_PUBLIC_KEY, push_enabled
from database.base import get_session
from database.models import PushSubscription, User
from services.auth_service import get_current_user
from services.i18n import tr

router = APIRouter(prefix="/api/push", tags=["Web Push"])

logger = logging.getLogger(__name__)


class SubscribeRequest(BaseModel):
    """PushSubscription JSON from the browser (PushManager.subscribe).

    expirationTime & co. are deliberately left unmodelled (Pydantic ignores
    unknown fields) — only endpoint + keys are relevant.
    """

    endpoint: str
    keys: dict


class UnsubscribeRequest(BaseModel):
    endpoint: str


@router.get("/status")
async def push_status(user: User = Depends(get_current_user)):
    """Feature status + public VAPID key for PushManager.subscribe."""
    enabled = push_enabled()
    return {"enabled": enabled, "public_key": VAPID_PUBLIC_KEY if enabled else ""}


@router.post("/subscribe")
async def push_subscribe(
    data: SubscribeRequest,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Store or update subscription (dedupe via endpoint).

    Called by the service worker (subscribe + pushsubscriptionchange,
    i.e. key rotation) and by the "Enable push" button in the
    bell menu.
    """
    p256dh = (data.keys or {}).get("p256dh", "")
    auth = (data.keys or {}).get("auth", "")
    if not data.endpoint or not p256dh:
        raise HTTPException(400, tr("Invalid push subscription."))

    user_agent = (request.headers.get("user-agent") or "")[:300]
    row = session.exec(
        select(PushSubscription).where(PushSubscription.endpoint == data.endpoint)
    ).first()
    if row:
        # Same browser, (possibly different account): the endpoint now belongs
        # to the current user — the old assignment would be dead weight.
        row.user_id = user.id  # type: ignore[arg-type]
        row.p256dh = p256dh
        row.auth = auth
        row.user_agent = user_agent
        session.add(row)
    else:
        session.add(
            PushSubscription(
                user_id=user.id,  # type: ignore[arg-type]
                endpoint=data.endpoint,
                p256dh=p256dh,
                auth=auth,
                user_agent=user_agent,
            )
        )
    session.commit()
    return {"ok": True}


@router.post("/unsubscribe")
async def push_unsubscribe(
    data: UnsubscribeRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Delete the user's subscription ("Disable push" in the bell menu)."""
    row = session.exec(
        select(PushSubscription).where(PushSubscription.endpoint == data.endpoint)
    ).first()
    if row and row.user_id == user.id:
        session.delete(row)
        session.commit()
    return {"ok": True}
