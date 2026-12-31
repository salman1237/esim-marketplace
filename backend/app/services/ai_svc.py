"""The AI assistant on support chat - FR-C506/C508-C511, FR-C513-C516.

A second writer on the ticket's existing send path (docs/Architecture.md
"AI assistant"): triggered after a CUSTOMER message commits, it reads the
thread's recent history, lets the model call kb_svc's tools (packages,
the customer's own orders, help articles), and posts its answer through
the SAME support_svc.post_message() every other message goes through.

The answer can carry cards: a PRODUCT_LIST (several packages, each with
Buy Now) or an ORDER_SHARE. Every id the model asks to show must have
come back from one of its own tool calls in this run - an id the model
invents is dropped, never posted (and post_message re-checks visibility
and ownership on top).

Guardrails are enforced in code on a structured field (needs_human), not
left to the model's free text: on a handoff the canned message is posted
instead of whatever the model wrote, `ai_enabled` goes false immediately
and the ticket goes back to OPEN for staff - only FR-C511's explicit
staff action turns the AI back on (Rules.md).
"""
import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger
from app.models.support import SenderType, SupportTicket, TicketStatus
from app.models.user import User
from app.services import ai_config_svc, kb_svc, support_svc
from app.services.ai_config_svc import AIConfig
from app.services.ws_manager import manager

logger = get_logger(__name__)

HANDOFF_MESSAGE = "Thanks for reaching out - a team member will take it from here and get back to you shortly."
HANDOFF_MESSAGE_BN = "যোগাযোগ করার জন্য ধন্যবাদ - আমাদের একজন টিম মেম্বার বিষয়টি দেখছেন এবং শিগগিরই আপনাকে জানাবেন।"

MAX_TOOL_ROUNDS = 4
MAX_ORDER_CARDS = 5
HISTORY_MESSAGES = 12
_BENGALI = re.compile(r"[ঀ-৿]")

SYSTEM_PROMPT = """You are Triptel's support assistant, chatting live with a customer of Triptel, a travel eSIM marketplace (triptel.co).

LANGUAGE: Reply entirely in the language and script the customer is using (Bengali -> Bengali, English -> English, Banglish -> match it). Never mix in words from any other language; package names, numbers and order numbers stay as they are.

TOOLS - always use them instead of guessing anything about packages, prices or orders:
- search_packages: eSIM packages for a destination. Pass the country's English name ("বাংলাদেশ", "Bangladeshi", "BD" -> "Bangladesh"). Use the filters for budget, data, days or unlimited. Regional packages that also cover the country are included and marked regional.
- get_my_orders / get_order: the customer's OWN orders only (status, eSIM status, data usage). Signed-in customers only. "My latest order" = get_my_orders with limit 1.
- search_help: Triptel's help articles - check it for any how-to or troubleshooting question.

CARDS: Each tool result item has a short "ref" (P1, P2... for packages, O1, O2... for orders). The chat shows a card for every ref you return - a package card has a Buy Now button; an order card opens that eSIM's page (QR code, install steps, usage).
- Recommending or listing packages: put their refs in "show_package_refs", in the order to show them. Asked for all packages of a destination: include all of them (up to 20). Don't repeat every price/data amount in the text - the cards show it; summarise and point out a good pick.
- About specific orders: put their refs in "show_order_refs" (up to 5).
- Only use refs from this conversation's tool results. Refs are internal - NEVER write them in the reply text; describe a package by its data and days ("the 7 GB / 7-day one") and an order by its order number.
- You can't buy for the customer - tell them to tap Buy Now on the card.

ORDER STATUS MEANINGS: COMPLETED = delivered, the eSIM is ready. PENDING / PAID / PROCESSING = still being prepared - normal, never call it failed; it usually finishes within minutes and then appears in My eSIMs. FAILED = the purchase didn't go through; any wallet charge is refunded automatically. eSIM ALLOCATED or RELEASED = ready to install, not installed yet; INSTALLED = installed, not used yet; ACTIVE = in use; EXPIRED = validity ended. Validity starts at first activation, not at purchase.

ESIM PROBLEMS: When the customer talks about an eSIM they already have ("installed", "not working", "data left"), look at their recent orders (get_my_orders, limit 5), not only the newest one, and pick the order whose eSIM matches (INSTALLED/ACTIVE for "not working", the right destination). If several could match, ask which one. Then give the standard steps: install from the QR / button on the eSIM's page in My eSIMs, turn on Data Roaming for the eSIM line, choose the eSIM for mobile data, toggle airplane mode or restart, and make sure the phone is eSIM-compatible and carrier-unlocked.

GUESTS: If the customer isn't signed in and asks about an order, ask them to sign in - their chat moves with them. Don't offer to look orders up by number or email; you can't.

HAND OFF TO A HUMAN (needs_human = true) when the customer asks for a refund, cancellation, chargeback or dispute; says they were charged but got nothing or money is missing; wants account changes (email, password, deleting the account); asks for a person; is still stuck after you've tried; or you genuinely can't help with your tools. Never promise a refund, credit, compensation or anything you can't do. Do NOT hand off just because a search or order lookup found nothing - say so and ask a short clarifying question.

STYLE: Friendly and short - about 60 words at most, 1-4 sentences. Plain text: no markdown, tables or headings; a short numbered list only for step-by-step instructions. Prices are in EUR (€).

FINAL ANSWER: ONLY a JSON object: {"reply": "...", "show_package_refs": [], "show_order_refs": [], "needs_human": false}"""

TOOLS = [
    {"type": "function", "function": {
        "name": "search_packages",
        "description": "Search eSIM packages the customer can buy now. Results are sorted; each package has a ref (P1, P2...), data, validity and EUR price.",
        "parameters": {
            "type": "object",
            "properties": {
                "country": {"type": "string", "description": "Destination country's English name, e.g. 'Bangladesh', 'United Arab Emirates'. Omit for a keyword search."},
                "query": {"type": "string", "description": "Keywords, only when no country applies (e.g. 'Europe', 'Global')."},
                "max_price_eur": {"type": "number"},
                "min_data_gb": {"type": "number"},
                "min_validity_days": {"type": "integer"},
                "max_validity_days": {"type": "integer"},
                "unlimited_only": {"type": "boolean"},
                "sort": {"type": "string", "enum": ["recommended", "price_asc", "price_desc", "data_desc", "validity_desc"]},
                "limit": {"type": "integer", "description": "Max packages to return, 1-20."},
            },
            "additionalProperties": False,
        },
    }},
    {"type": "function", "function": {
        "name": "get_my_orders",
        "description": "The signed-in customer's own orders, newest first, with order and eSIM status and data usage.",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "1-10, default 5. Use 1 for 'my latest order'."}},
            "additionalProperties": False,
        },
    }},
    {"type": "function", "function": {
        "name": "get_order",
        "description": "One of the signed-in customer's own orders by order number (e.g. ORD-20261129-ABC123).",
        "parameters": {
            "type": "object",
            "properties": {"order_no": {"type": "string"}},
            "required": ["order_no"],
            "additionalProperties": False,
        },
    }},
    {"type": "function", "function": {
        "name": "search_help",
        "description": "Search Triptel's help articles (installation, activation, top-ups, policies).",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    }},
]


def handoff_message(history_text: str) -> str:
    return HANDOFF_MESSAGE_BN if _BENGALI.search(history_text or "") else HANDOFF_MESSAGE


def _message_for_model(m) -> Optional[dict]:
    """One thread message as the model sees it. Cards are spelled out by
    name, in order, so a follow-up ("the second one", "what about that
    order?") has something to refer to - the model re-runs a search to
    show one again, since refs only live for one run."""
    text = m.body if m.body and m.body != "(attachment only)" else ""
    notes = []
    if m.shared_products:
        notes.append("package cards shown: " + "; ".join(
            f"{i}. {p.title_en}" for i, p in enumerate(m.shared_products, 1)))
    if m.shared_product:
        notes.append(f"package card: {m.shared_product.title_en}")
    if m.shared_order:
        notes.append(f"order card: {m.shared_order.order_no}")
    if m.attachments:
        notes.append(f"{len(m.attachments)} file(s) attached")
    if notes:
        text = (text + "\n" if text else "") + "[" + " | ".join(notes) + "]"
    if not text:
        return None
    if m.sender_type == SenderType.AI:
        return {"role": "assistant", "content": text}
    if m.sender_type == SenderType.STAFF:
        return {"role": "assistant", "content": f"[Support staff] {text}"}
    return {"role": "user", "content": text}


async def _context_message(db: AsyncSession, ticket: SupportTicket) -> str:
    lines = [f"Today is {datetime.now(timezone.utc).date().isoformat()}."]
    if ticket.user_id:
        username = (await db.execute(select(User.username).where(User.id == ticket.user_id))).scalar_one_or_none()
        lines.append(f"The customer is signed in as '{username}'. Order tools work.")
    else:
        lines.append("The customer is NOT signed in (guest chat). Order tools won't work - ask them to sign in for order questions.")
    lines.append(f"Ticket subject: {ticket.subject}")
    if ticket.order_id and ticket.user_id:
        order = await kb_svc.get_order(db, ticket.user_id, ticket.order_id)
        if "order" in order:
            lines.append(f"This ticket is about order {order['order']['order_no']}: " + json.dumps(order["order"]))
    return "\n".join(lines)


async def _complete(messages: list, *, allow_tools: bool, config: AIConfig) -> dict:
    payload = {
        "model": config.deployment,
        "messages": messages,
        # gpt-5-mini is a reasoning model - this cap covers the internal
        # reasoning AND the visible reply combined (Architecture.md).
        "max_completion_tokens": 2000,
        "reasoning_effort": "low",
        "response_format": {"type": "json_object"},
        "tools": TOOLS,
        "tool_choice": "auto" if allow_tools else "none",
    }
    return await _post(config, payload, timeout=30.0)


def _url(config: AIConfig) -> str:
    return f"{config.endpoint.rstrip('/')}/openai/v1/chat/completions"


async def _post(config: AIConfig, payload: dict, *, timeout: float) -> dict:
    # follow_redirects stays off (httpx's default): the key goes to the
    # endpoint an admin typed and nowhere a redirect points.
    async with httpx.AsyncClient(timeout=timeout) as client:
        res = await client.post(_url(config), json=payload, headers={"Authorization": f"Bearer {config.api_key}"})
        res.raise_for_status()
        return res.json()


async def check_connection(config: AIConfig) -> dict:
    """One tiny request with the same parameters a real reply uses, so a
    model that rejects them fails here rather than on a customer. Returns
    {"ok", "message"}; never the key, never the provider's raw response."""
    if not (config.endpoint and config.api_key and config.deployment):
        return {"ok": False, "message": "No connection is configured"}
    payload = {
        "model": config.deployment,
        "messages": [{"role": "user", "content": 'Reply with the JSON {"ok": true}.'}],
        "max_completion_tokens": 200,
        "reasoning_effort": "low",
        "response_format": {"type": "json_object"},
    }
    try:
        data = await _post(config, payload, timeout=20.0)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        logger.warning("ai_connection_test_failed", status=code, endpoint=config.endpoint)
        if code in (401, 403):
            return {"ok": False, "message": f"The endpoint refused this API key ({code})"}
        if code == 404:
            return {"ok": False, "message": "Not found (404): check the endpoint URL and the model (deployment) name"}
        if code == 400:
            return {"ok": False, "message": "The model rejected the request (400): it may not support the settings the assistant uses"}
        if code == 429:
            return {"ok": False, "message": "The endpoint is rate-limiting (429): the connection works, try again shortly"}
        return {"ok": False, "message": f"The endpoint answered with an error ({code})"}
    except Exception as exc:
        logger.warning("ai_connection_test_failed", error_type=type(exc).__name__, endpoint=config.endpoint)
        return {"ok": False, "message": "Couldn't reach the endpoint: check the URL"}
    if not isinstance(data, dict) or not data.get("choices"):
        return {"ok": False, "message": "The endpoint answered, but not like an OpenAI chat model"}
    return {"ok": True, "message": f"Connected: {config.deployment} answered"}


def _to_refs(items: list, prefix: str, seen: dict) -> None:
    """Swaps each item's id for a short ref ("P1", "O2") and records ref ->
    id in `refs` - the allow-list of what the final answer may show as a
    card. Short refs instead of 36-character UUIDs also cut what the model
    has to read and write (a 20-package answer was ~1-2s slower with ids)."""
    refs = seen["products" if prefix == "P" else "orders"]
    labels = seen["labels"]
    for item in items:
        ref = f"{prefix}{len(refs) + 1}"
        refs[ref] = item.pop("id")
        item["ref"] = ref
        labels[ref] = (
            f"{item['data']} / {item['validity_days']} days" if prefix == "P" else item.get("order_no", ref)
        )


_REF = re.compile(r"\b([PO]\d{1,2})\b")


def _unref(text: str, labels: dict) -> str:
    """Safety net for the prompt rule: a ref the model still wrote into
    its reply ("P5 is a good pick") is replaced with what it stands for -
    a customer should never see an internal handle."""
    return _REF.sub(lambda m: labels.get(m.group(1), m.group(0)), text)


async def _run_tool(db: AsyncSession, ticket: SupportTicket, name: str, args: dict, seen: dict) -> dict:
    if name == "search_packages":
        result = await kb_svc.search_packages(
            db, country=args.get("country"), query=args.get("query"),
            max_price_eur=args.get("max_price_eur"), min_data_gb=args.get("min_data_gb"),
            min_validity_days=args.get("min_validity_days"), max_validity_days=args.get("max_validity_days"),
            unlimited_only=bool(args.get("unlimited_only")), sort=args.get("sort") or "recommended",
            limit=args.get("limit") or kb_svc.MAX_PACKAGES,
        )
        _to_refs(result.get("packages", []), "P", seen)
    elif name == "get_my_orders":
        result = await kb_svc.get_my_orders(db, ticket.user_id, limit=args.get("limit") or 5)
        _to_refs(result.get("orders", []), "O", seen)
    elif name == "get_order":
        result = await kb_svc.get_order(db, ticket.user_id, args.get("order_no") or "")
        if "order" in result:
            _to_refs([result["order"]], "O", seen)
    elif name == "search_help":
        result = await kb_svc.search_help(db, args.get("query") or "")
    else:
        result = {"error": f"Unknown tool '{name}'."}
    return result


async def reply(db: AsyncSession, ticket: SupportTicket, history: list, config: Optional[AIConfig] = None) -> Optional[dict]:
    """Returns {"body", "product_ids", "order_ids", "needs_human"}, or None
    if the AI couldn't produce a reply at all (not configured, the call
    failed, or it never reached an answer) - Non_Functional_Requirements:
    this degrades to "no AI reply, ticket waits for staff normally",
    never a reply pretending to be grounded."""
    config = config or await ai_config_svc.get_ai_config(db)
    if not config.configured:
        return None

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "system", "content": await _context_message(db, ticket)},
        *history,
    ]
    seen = {"products": {}, "orders": {}, "labels": {}}  # ref -> real id / readable label, filled by _run_tool
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    try:
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            data = await _complete(messages, allow_tools=round_no < MAX_TOOL_ROUNDS, config=config)
            for k in usage:
                usage[k] += (data.get("usage") or {}).get(k, 0)
            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                parsed = json.loads(msg.get("content") or "")
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
            for call in tool_calls:
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = {}
                result = await _run_tool(db, ticket, call["function"]["name"], args, seen)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)})
            await _typing(ticket.id)
        else:
            return None
    except Exception as exc:
        logger.warning("ai_reply_failed", ticket_id=ticket.id, error=str(exc), error_type=type(exc).__name__)
        return None
    finally:
        logger.info("ai_reply_usage", ticket_id=ticket.id, **usage)

    def resolve(key: str, refs: dict, cap: int) -> list[str]:
        """Refs the model returned -> real ids. A ref no tool returned in
        this run (invented, or remembered from an earlier turn) is dropped."""
        wanted = parsed.get(key) or []
        if not isinstance(wanted, list):
            return []
        ids = [refs[r] for r in wanted if isinstance(r, str) and r in refs]
        return list(dict.fromkeys(ids))[:cap]

    reply_text = _unref((parsed.get("reply") or "").strip(), seen["labels"])
    if parsed.get("needs_human") or not reply_text:
        return {"body": None, "product_ids": [], "order_ids": [], "needs_human": True}
    return {
        "body": reply_text,
        "product_ids": resolve("show_package_refs", seen["products"], support_svc.MAX_PRODUCTS_PER_LIST),
        "order_ids": resolve("show_order_refs", seen["orders"], MAX_ORDER_CARDS),
        "needs_human": False,
    }


async def _typing(ticket_id: str) -> None:
    """Shows "Support is typing..." while the model works - the client
    clears it on its own after ~3s, so each tool round re-sends it."""
    try:
        await manager.broadcast_to_ticket(ticket_id, {"type": "typing", "from": "staff"})
    except Exception:
        pass


_locks: dict[str, asyncio.Lock] = {}


async def generate_and_post(db: AsyncSession, ticket_id: str) -> None:
    """The actual generate-then-post logic, taking its session as a
    parameter - this is what's unit-tested directly; only the fire-and-
    forget wrapper below opens a fresh session (same split as
    notify_svc.send_notice/notify_background).

    One run at a time per ticket: a customer sending two messages in quick
    succession gets one answer covering both, not two overlapping replies.
    Whoever runs second sees the newest message is already the AI's and
    stops."""
    lock = _locks.setdefault(ticket_id, asyncio.Lock())
    async with lock:
        ticket = (await db.execute(
            select(SupportTicket).options(*support_svc.thread_load_options())
            .where(SupportTicket.id == ticket_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        # Re-checked against a fresh read, not trusted from the caller's
        # own (possibly stale) copy - staff may have replied in between.
        if not ticket or not ticket.ai_enabled or not ticket.messages:
            return
        if ticket.messages[-1].sender_type != SenderType.CUSTOMER:
            return
        # Before the typing indicator: with the assistant switched off in
        # the admin console, the customer must not see "Triptel AI is typing".
        config = await ai_config_svc.get_ai_config(db)
        if not config.configured:
            return

        await _typing(ticket.id)
        history = [m for m in (_message_for_model(m) for m in ticket.messages[-HISTORY_MESSAGES:]) if m]
        result = await reply(db, ticket, history, config)
        if not result:
            return

        if result["needs_human"]:
            customer_text = " ".join(h["content"] for h in history if h["role"] == "user")
            message = await support_svc.post_message(
                db, ticket, None, body=handoff_message(customer_text), attachments=[], sender_type=SenderType.AI,
            )
            ticket.ai_enabled = False
            ticket.status = TicketStatus.OPEN
            posted = [message]
        else:
            posted = []
            body = result["body"]
            cards = [{"shared_order_id": oid} for oid in result["order_ids"]]
            if ids := result["product_ids"]:
                cards.append({"shared_product_id": ids[0]} if len(ids) == 1 else {"shared_product_ids": ids})
            for card in cards:
                # post_message re-checks visibility/ownership itself; a card
                # it refuses is dropped rather than losing the whole answer.
                try:
                    posted.append(await support_svc.post_message(
                        db, ticket, None, body=body, attachments=[], sender_type=SenderType.AI, **card,
                    ))
                    body = ""
                except support_svc.SupportError as exc:
                    logger.warning("ai_card_rejected", ticket_id=ticket.id, card=card, error=str(exc))
            if body:
                posted.append(await support_svc.post_message(
                    db, ticket, None, body=body, attachments=[], sender_type=SenderType.AI,
                ))
        await db.commit()
        for message in posted:
            await support_svc.broadcast_message(db, ticket, message, author=None)


_tasks: set = set()


def maybe_auto_reply(ticket_id: str, *, is_customer_message: bool, ai_enabled: bool) -> None:
    """FR-C508: fire-and-forget from the REST write path, same pattern as
    notify_svc.notify_background - opens its own session, because the
    request's session closes as soon as the response returns. Both
    booleans are the caller's cheap, already-known check; generate_and_post
    re-checks against a fresh read before calling the model, and checks the
    assistant is configured and switched on (an admin setting, so it needs
    the database - not known here)."""
    if not is_customer_message or not ai_enabled:
        return

    async def _run():
        try:
            async with AsyncSessionLocal() as db:
                await generate_and_post(db, ticket_id)
        except Exception as exc:
            logger.warning("ai_auto_reply_failed", ticket_id=ticket_id, error=str(exc), error_type=type(exc).__name__)

    task = asyncio.create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
