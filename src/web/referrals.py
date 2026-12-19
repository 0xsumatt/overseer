"""Who may see referral links, and which. Promoting crypto derivatives to UK
retail is restricted by the FCA, so they are withheld wherever the visitor
could be in the UK, which includes any visitor whose country is unknown."""

from __future__ import annotations

from flask import current_app, g, request

from core.enums import Exchange

REFERRAL_BLOCKED_COUNTRIES = frozenset({"GB"})


def load_referrals(tables: dict) -> dict[str, str]:
    """symbols.toml's [referrals]: one https sign-up link per exchange id. A
    typo stops the app at startup rather than silently dropping a link."""
    referrals = tables.get("referrals", {})
    known = {exchange.value for exchange in Exchange}
    for exchange, url in referrals.items():
        if exchange not in known:
            raise ValueError(f"[referrals] {exchange!r} is not an exchange id: {', '.join(sorted(known))}")
        if not (isinstance(url, str) and url.startswith("https://")):
            raise ValueError(f"[referrals] {exchange}: the link must start with https://")
    return dict(referrals)


def visitor_country() -> str | None:
    """This request's country, looked up once per request."""
    if "visitor_country" not in g:
        g.visitor_country = current_app.extensions["country_lookup"].country(request.remote_addr)
    return g.visitor_country


def referral_links_allowed() -> bool:
    """Only where the country is known and not barred: an address the database
    lacks, or no database at all, gets no referral links."""
    country = visitor_country()
    return country is not None and country not in REFERRAL_BLOCKED_COUNTRIES


def referral_links() -> dict[str, str]:
    """Sign-up links by exchange id for this visitor; empty where barred."""
    return current_app.extensions["referrals"] if referral_links_allowed() else {}
