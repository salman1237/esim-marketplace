"""FR-C502-C505: what the AI assistant is allowed to know. Plain keyword
SQL against existing tables + the new faq_articles table - no vector DB,
no embedding model (see docs/Architecture.md "AI assistant", DECISIONS.md
2026-11-29).
"""
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.faq import FaqArticle
from app.models.order import ESIMProfile, ESIMStatus, Order, OrderStatus, PaymentMethod
from app.models.support import SupportTicket, new_reference
from app.services import kb_svc
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio


async def _make_ticket(db_session, user_id: str, order_id: str | None = None) -> SupportTicket:
    ticket = SupportTicket(
        reference=new_reference(), user_id=user_id, subject="Test ticket",
        order_id=order_id,
    )
    db_session.add(ticket)
    await db_session.commit()
    await db_session.refresh(ticket)
    return ticket


async def test_find_products_matches_by_title_or_country_keyword(client, db_session):
    product = await create_test_product(db_session)
    # The product's own title is random per test (conftest's
    # create_test_product suffixes it) - search on exactly that word
    # rather than a fixed guess.
    found = await kb_svc.find_products(db_session, product.title_en.split()[1])
    assert any(p.id == product.id for p in found)

    unrelated = await kb_svc.find_products(db_session, "zzzznonexistentquery")
    assert unrelated == []


async def test_find_products_never_surfaces_an_inactive_product(client, db_session):
    product = await create_test_product(db_session)
    product.is_active = False
    await db_session.commit()

    found = await kb_svc.find_products(db_session, product.title_en.split()[1])
    assert found == []


async def test_find_faq_matches_title_body_or_tags(client, db_session):
    article = FaqArticle(
        title="eSIM not activating", body="Try toggling airplane mode and reconnecting.",
        tags="activation,troubleshooting", is_active=True,
    )
    db_session.add(article)
    await db_session.commit()

    by_title = await kb_svc.find_faq(db_session, "my esim won't activate")
    assert any(a.id == article.id for a in by_title)

    by_tag = await kb_svc.find_faq(db_session, "troubleshooting steps please")
    assert any(a.id == article.id for a in by_tag)

    unrelated = await kb_svc.find_faq(db_session, "zzzznonexistentquery")
    assert unrelated == []


async def test_find_faq_never_surfaces_an_inactive_article(client, db_session):
    article = FaqArticle(title="Draft article", body="Not ready yet.", tags="", is_active=False)
    db_session.add(article)
    await db_session.commit()

    found = await kb_svc.find_faq(db_session, "draft article not ready")
    assert found == []


async def test_ticket_order_context_returns_none_without_a_linked_order(client, db_session):
    user = await register_and_login(client, "kbnoorderuser")
    ticket = await _make_ticket(db_session, user["user_id"])
    assert await kb_svc.ticket_order_context(db_session, ticket) is None


async def test_ticket_order_context_summarizes_the_linked_order(client, db_session):
    user = await register_and_login(client, "kborderuser")
    product = await create_test_product(db_session)
    order = Order(
        order_no=f"ORD-TEST-{uuid.uuid4().hex[:10].upper()}",
        buyer_id=user["user_id"], beneficiary_id=user["user_id"],
        product_id=product.id, total_amount=product.retail_price, currency="EUR",
        payment_method=PaymentMethod.WALLET, status=OrderStatus.COMPLETED,
    )
    db_session.add(order)
    await db_session.flush()
    profile = ESIMProfile(
        order_id=order.id, beneficiary_id=user["user_id"], status=ESIMStatus.ACTIVE,
    )
    db_session.add(profile)
    await db_session.commit()

    ticket = await _make_ticket(db_session, user["user_id"], order_id=order.id)
    context = await kb_svc.ticket_order_context(db_session, ticket)
    assert context is not None
    assert context["order_no"] == order.order_no
    assert context["order_status"] == "COMPLETED"
    assert context["product_title"] == product.title_en
    assert context["esim_status"] == "ACTIVE"


async def test_build_context_assembles_order_catalog_and_faq_pieces(client, db_session):
    user = await register_and_login(client, "kbcontextuser")
    product = await create_test_product(db_session)
    order = Order(
        order_no=f"ORD-TEST-{uuid.uuid4().hex[:10].upper()}",
        buyer_id=user["user_id"], beneficiary_id=user["user_id"],
        product_id=product.id, total_amount=product.retail_price, currency="EUR",
        payment_method=PaymentMethod.WALLET, status=OrderStatus.PROCESSING,
    )
    db_session.add(order)
    await db_session.flush()
    ticket = await _make_ticket(db_session, user["user_id"], order_id=order.id)
    article = FaqArticle(title="Activation help", body="Toggle airplane mode.", tags="", is_active=True)
    db_session.add(article)
    await db_session.commit()

    context = await kb_svc.build_context(db_session, ticket, f"Question about {product.title_en} and activation help")
    assert order.order_no in context
    assert product.title_en in context
    assert "Toggle airplane mode." in context


async def test_build_context_is_empty_when_nothing_matches(client, db_session):
    user = await register_and_login(client, "kbemptyuser")
    ticket = await _make_ticket(db_session, user["user_id"])
    context = await kb_svc.build_context(db_session, ticket, "zzzznonexistentquery")
    assert context == ""
