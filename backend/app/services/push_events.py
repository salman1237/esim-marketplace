"""FR-N04: the customer's own events as push notifications (and in-app inbox
entries): a support reply, an eSIM ready to install, a refund, wallet credit,
a withdrawal decision, data added to an eSIM.

Call sites are in the middle of transactions they don't own, so they never
send anything themselves. `queue()` parks the notification on the session,
and it goes out only once that session COMMITS (a rolled-back refund must
not tell anyone they were refunded). Delivery then runs as a background task
with its own session - push_svc.create_and_send commits, which must never
happen inside a caller's transaction - so a slow Firebase call can't hold up
a payment callback either.

A notification can never fail the thing it reports on: every error here is
logged and swallowed.

The ticket-watching check (`ws_manager.customer_watching`) reads in-memory
WebSocket state, which is right because the backend is one container today
(CLAUDE.md); with several, a customer watching on another instance would
still get the push - a harmless duplicate, not a lost message.
"""
import asyncio
from typing import Optional

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger

logger = get_logger(__name__)

PENDING_KEY = "triptel_pending_push"
BODY_MAX = 160

# Kinds (push_notifications.kind is String(20)); the admin tab labels them.
SUPPORT_REPLY = "SUPPORT_REPLY"
ESIM_READY = "ESIM_READY"
ORDER_REFUNDED = "ORDER_REFUNDED"
WALLET_CREDIT = "WALLET_CREDIT"
WITHDRAWAL = "WITHDRAWAL"
ESIM_TOPUP = "ESIM_TOPUP"


def short(text: Optional[str], limit: int = BODY_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def queue(
    db: AsyncSession,
    *,
    user_id: Optional[str],
    kind: str,
    title: str,
    body: str,
    data: Optional[dict] = None,
    dedupe_key: Optional[str] = None,
    esim_profile_id: Optional[str] = None,
    coalesce_key: Optional[str] = None,
    unless_watching_ticket: Optional[str] = None,
) -> None:
    """Send this to `user_id` once `db` commits. No user (a guest ticket, a
    deleted account) means nothing to send to - silently skipped.

    `dedupe_key` is stored (unique): the same event can never notify twice,
    whichever path reports it. `coalesce_key` only merges within this one
    transaction (the AI posting three messages in one turn = one push).
    `unless_watching_ticket` drops it if the customer has that chat open
    right now - they've already seen the reply live."""
    if not user_id:
        return
    try:
        pending = db.sync_session.info.setdefault(PENDING_KEY, [])
        if coalesce_key and any(p.get("_coalesce") == coalesce_key for p in pending):
            return
        pending.append({
            "user_id": user_id, "kind": kind, "title": short(title, 120), "body": short(body),
            # FCM data values must be strings.
            "data": {k: str(v) for k, v in (data or {}).items() if v is not None},
            "dedupe_key": dedupe_key, "esim_profile_id": esim_profile_id,
            "_coalesce": coalesce_key, "_unless_watching_ticket": unless_watching_ticket,
        })
    except Exception as e:  # never let a notice break the caller
        logger.warning("push_event_queue_failed", kind=kind, error=str(e))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    pending = session.info.pop(PENDING_KEY, None)
    for item in pending or ():
        _dispatch(item)


@event.listens_for(Session, "after_soft_rollback")
def _after_rollback(session: Session, previous_transaction) -> None:
    # The outer transaction rolled back: whatever it reported didn't happen.
    # A savepoint rollback (create_and_send's duplicate guard, say) leaves
    # the rest of the transaction - and its notifications - standing.
    if not previous_transaction.nested:
        session.info.pop(PENDING_KEY, None)


_tasks: set = set()


def _dispatch(item: dict) -> None:
    """Hand one committed event to a background task. Replaced in tests."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_send(item))
    # The loop only keeps weak references to tasks.
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _send(item: dict) -> None:
    from app.services import push_svc
    from app.services.ws_manager import manager

    item = dict(item)
    item.pop("_coalesce", None)
    ticket_id = item.pop("_unless_watching_ticket", None)
    try:
        if ticket_id and manager.customer_watching(ticket_id):
            return
        async with AsyncSessionLocal() as db:
            await push_svc.create_and_send(db, **item)
    except Exception as e:
        logger.warning("push_event_send_failed", kind=item.get("kind"), error=str(e))


# --- The events --------------------------------------------------------------

def support_reply(db: AsyncSession, *, ticket, body: str, is_ai: bool, message_type: str = "TEXT") -> None:
    if not getattr(ticket, "user_id", None):
        return  # guest ticket: no account, no device
    if message_type == "PRODUCT_LIST" or message_type == "PRODUCT_SHARE":
        preview = body if body and body != "(attachment only)" else "Sent you some plans to look at."
    elif message_type == "ORDER_SHARE":
        preview = body or "Shared an order with you."
    else:
        preview = "Sent an attachment." if (not body or body == "(attachment only)") else body
    queue(
        db, user_id=ticket.user_id, kind=SUPPORT_REPLY,
        title="Triptel AI replied" if is_ai else "Triptel Support replied",
        body=preview,
        data={"type": "support", "ticket_id": ticket.id},
        coalesce_key=f"support-{ticket.id}",
        unless_watching_ticket=ticket.id,
    )


def esim_ready(db: AsyncSession, *, user_id: Optional[str], order_id: str, order_no: str,
               profile_id: str, product_title: str) -> None:
    queue(
        db, user_id=user_id, kind=ESIM_READY,
        title="Your eSIM is ready",
        body=f"{product_title} is ready to install. Tap to set it up.",
        data={"type": "esim", "esim_id": profile_id, "order_no": order_no},
        dedupe_key=f"esim-ready-{order_id}", esim_profile_id=profile_id,
    )


def order_refunded(db: AsyncSession, *, user_id: Optional[str], order_id: str, order_no: str,
                   cancelled: bool) -> None:
    if cancelled:
        title = "eSIM cancelled and refunded"
        body = (f"Your eSIM from order {order_no} was cancelled before it was installed. "
                "The full amount is back in your Triptel wallet.")
    else:
        title = "Order refunded"
        body = (f"We couldn't deliver order {order_no}, so the full amount "
                "went back to your Triptel wallet.")
    queue(
        db, user_id=user_id, kind=ORDER_REFUNDED, title=title, body=body,
        data={"type": "wallet", "order_no": order_no},
        dedupe_key=f"order-refunded-{order_id}",
    )


def wallet_credited(db: AsyncSession, *, user_id: Optional[str], ref: str, manual: bool) -> None:
    queue(
        db, user_id=user_id, kind=WALLET_CREDIT,
        title="Wallet topped up",
        body=("Your deposit was approved and the money is in your Triptel wallet." if manual
              else "Your payment went through and the money is in your Triptel wallet."),
        data={"type": "wallet"},
        dedupe_key=f"wallet-credit-{ref}",
    )


def deposit_rejected(db: AsyncSession, *, user_id: Optional[str], payment_id: str,
                     reason: Optional[str]) -> None:
    body = "Your manual deposit couldn't be approved, so nothing was added to your wallet."
    if reason and reason.strip():
        body += f" Reason: {reason.strip()}"
    queue(
        db, user_id=user_id, kind=WALLET_CREDIT, title="Deposit not approved", body=body,
        data={"type": "wallet"}, dedupe_key=f"deposit-rejected-{payment_id}",
    )


def withdrawal_decided(db: AsyncSession, *, user_id: Optional[str], request_id: str, reference_no: str,
                       paid: bool, reason: Optional[str] = None) -> None:
    if paid:
        title, body = "Withdrawal paid", f"Your withdrawal {reference_no} has been sent."
    else:
        title = "Withdrawal rejected"
        body = f"Your withdrawal {reference_no} was rejected and the amount is back in your wallet."
        if reason and reason.strip():
            body += f" Reason: {reason.strip()}"
    queue(
        db, user_id=user_id, kind=WITHDRAWAL, title=title, body=body,
        data={"type": "withdrawal", "withdrawal_id": request_id},
        dedupe_key=f"withdrawal-{request_id}-{'paid' if paid else 'rejected'}",
    )


def esim_topup_done(db: AsyncSession, *, user_id: Optional[str], topup_id: str, profile_id: str,
                    title: str, ok: bool) -> None:
    if ok:
        head, body = "Data added", f"{title} was added to your eSIM."
    else:
        head = "Top-up failed"
        body = f"We couldn't add {title} to your eSIM, so you've been refunded to your Triptel wallet."
    queue(
        db, user_id=user_id, kind=ESIM_TOPUP, title=head, body=body,
        data={"type": "esim", "esim_id": profile_id},
        dedupe_key=f"esim-topup-{topup_id}", esim_profile_id=profile_id,
    )
