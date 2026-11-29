"""The AI assistant on support chat - FR-C506/C508/C509/C510/C511.

A second writer on the ticket's existing send path (docs/Architecture.md
"AI assistant"): triggered after a CUSTOMER message commits, calls Azure
OpenAI (the user's own existing resource - gpt-5-mini, DECISIONS.md),
and posts its reply through the SAME support_svc.post_message() every
other message goes through - never a parallel write path.

Guardrails are enforced here in code, on a structured field the model is
asked to always fill in, not left to the model to reliably self-censor
in free text (Architecture.md "Guardrails live in the service, not just
the prompt"). On a refusal, `ai_enabled` is set false immediately -
before staff ever look, not waiting for FR-C509's own staff-reply
trigger - and only FR-C511's explicit staff action turns it back on.
"""
import asyncio
import json
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger
from app.models.support import SenderType, SupportTicket
from app.services import kb_svc, support_svc

logger = get_logger(__name__)

HANDOFF_MESSAGE = "Thanks for reaching out - a team member will take it from here and get back to you shortly."

# Rules.md "AI assistant guardrails": never attempt a refund, cancellation,
# dispute, account change, or an order-status claim the retrieved context
# doesn't actually support - a refusal here, not a careful attempt.
SYSTEM_PROMPT = """You are Triptel's support assistant, replying inside a live customer support chat for a travel eSIM marketplace.

Rules:
- Use ONLY the context given below. Never invent an order status, refund decision, or account detail that isn't in it.
- If the customer is asking for a refund, a cancellation, a dispute, any account-changing action, or an order/eSIM status question the context does not actually answer, set "needs_human" to true.
- You may recommend a package from the context's catalog matches, and answer from the context's help articles or linked-order summary.
- If you are not confident the context actually supports an answer, say so and set "needs_human" to true rather than guessing.
- Keep replies short (2-4 sentences), friendly, and specific.

Respond with ONLY a JSON object of this exact shape: {"reply": "<your reply text>", "needs_human": true or false}."""


async def reply(db: AsyncSession, ticket: SupportTicket, message_body: str) -> Optional[dict]:
    """Returns {"body": str, "needs_human": bool}, or None if the AI
    couldn't produce a reply at all (not configured, or the call failed -
    Non_Functional_Requirements.md: this degrades to "no AI reply, ticket
    waits for staff normally", never a reply pretending to be grounded)."""
    if not settings.azure_openai_configured:
        return None

    context = await kb_svc.build_context(db, ticket, message_body)
    user_content = f"Customer's message: {message_body}\n\nContext:\n{context or '(nothing relevant found)'}"

    url = f"{settings.AZURE_OPENAI_ENDPOINT.rstrip('/')}/openai/v1/chat/completions"
    payload = {
        "model": settings.AZURE_OPENAI_CHAT_DEPLOYMENT,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        # gpt-5-mini is a reasoning model - this cap covers the internal
        # reasoning pass AND the visible reply combined, not just the
        # latter (confirmed live during design - see Architecture.md).
        # "low" reasoning_effort is this model's latency lever, used on
        # every support-chat call.
        "max_completion_tokens": 600,
        "reasoning_effort": "low",
        "response_format": {"type": "json_object"},
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            res = await client.post(
                url, json=payload,
                headers={"Authorization": f"Bearer {settings.AZURE_OPENAI_API_KEY}"},
            )
            res.raise_for_status()
            data = res.json()
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        reply_text = (parsed.get("reply") or "").strip()
        needs_human = bool(parsed.get("needs_human"))
    except Exception as exc:
        logger.warning(
            "ai_reply_failed", ticket_id=ticket.id, error=str(exc), error_type=type(exc).__name__,
        )
        return None

    if needs_human or not reply_text:
        return {"body": HANDOFF_MESSAGE, "needs_human": True}
    return {"body": reply_text, "needs_human": False}


async def generate_and_post(db: AsyncSession, ticket_id: str, message_body: str) -> None:
    """The actual generate-then-post logic, taking its session as a
    parameter (unlike `maybe_auto_reply` below) - this is what's unit-
    tested directly against a test's own session; only the fire-and-
    forget wrapper opens a fresh `AsyncSessionLocal()`, same split
    notify_svc.send_notice/notify_background already uses."""
    ticket = (await db.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_id)
    )).scalar_one_or_none()
    # Re-checked against a fresh read, not trusted from the caller's own
    # (possibly now-stale) copy - a staff reply could have landed between
    # the trigger and this actually running.
    if not ticket or not ticket.ai_enabled:
        return

    result = await reply(db, ticket, message_body)
    if not result:
        return

    message = await support_svc.post_message(
        db, ticket, None, body=result["body"], attachments=[], sender_type=SenderType.AI,
    )
    if result["needs_human"]:
        ticket.ai_enabled = False
    await db.commit()
    await support_svc.broadcast_message(db, ticket, message, author=None)


_tasks: set = set()


def maybe_auto_reply(ticket_id: str, message_body: str, *, is_customer_message: bool, ai_enabled: bool) -> None:
    """FR-C508: fire-and-forget from the REST write path, same pattern as
    notify_svc.notify_background - opens its own session, because the
    request's session closes as soon as the response returns. Both
    booleans are the caller's cheap, already-known check (no AI reply to
    a STAFF/AI message, no AI reply once ai_enabled is already false);
    generate_and_post re-checks ai_enabled itself against a fresh read
    before actually calling the model, since this task can run after a
    short delay."""
    if not is_customer_message or not ai_enabled:
        return

    async def _run():
        async with AsyncSessionLocal() as db:
            await generate_and_post(db, ticket_id, message_body)

    task = asyncio.create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
