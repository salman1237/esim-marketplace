"""Who a Partner API order is for.

An order sent without `customer` belongs to an unnamed placeholder account
(user_<random>@customer.esim.local). Nobody can sign in to one, so nothing
is ever sent to it and its address is never shown to a partner as if it
were their customer's.
"""
from app.models.user import User

PLACEHOLDER_EMAIL_DOMAIN = "customer.esim.local"


def is_placeholder_customer(user: User | None) -> bool:
    return bool(user) and (user.email or "").lower().endswith("@" + PLACEHOLDER_EMAIL_DOMAIN)
