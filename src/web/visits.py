"""Counts how often each page is opened, and nothing about who opened it.

All that is kept is a daily tally per page and per site people came from
(migration 025): no cookie, script, address, browser, country or time of day, so
no two visits can be tied together. A browser says in its request when someone
opens a page (the Sec-Fetch headers), which scripts posing as one do not.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import date, timedelta
from typing import Any

from flask import Flask, request
from flask_login import current_user

# Where a page was opened from, when not from a site that names itself.
INSIDE = ""               # another page here
DIRECT = "direct"         # typed, bookmarked, or a link in an app
UNNAMED = "unnamed"       # a site that keeps its name to itself

DAYS_SHOWN = 30

_BOTS = re.compile(r"bot|crawl|spider|preview|headless|lighthouse", re.IGNORECASE)
_SITE = re.compile(r"https?://(?:www\.)?([a-z0-9.-]{1,100})(?=[:/]|$)")


def opened_from(headers: Mapping[str, str]) -> str | None:
    """Where someone came from to open the page a request asks for, or None
    when nobody did: a script, crawler, link preview, frame or reload."""
    if headers.get("Sec-Fetch-Mode") != "navigate" or headers.get("Sec-Fetch-Dest") != "document":
        return None
    if headers.get("Cache-Control") in ("max-age=0", "no-cache"):      # a reload
        return None
    # A browser prerenders an address it is nearly sure of, which then opens
    # without asking again; a plain prefetch may never be seen.
    purpose = headers.get("Sec-Purpose", "")
    if (purpose and "prerender" not in purpose) or _BOTS.search(headers.get("User-Agent", "")):
        return None
    if headers.get("Sec-Fetch-Site") == "same-origin":
        return INSIDE
    if headers.get("Sec-Fetch-Site") == "none":
        return DIRECT
    named = _SITE.match(headers.get("Referer", "").lower())
    return named[1] if named else UNNAMED


def count_visits(app: Flask, endpoints: Collection[str]) -> None:
    """Tally every opening of these pages, signed-in visitors' aside, once the
    page itself has been sent."""
    store = app.extensions["read_storage"]

    def tally(page: str, source: str) -> None:
        try:
            store.count_view(page, source)
        except Exception:                    # a lost count must never cost anyone a page
            app.logger.exception("page view not counted")

    @app.after_request
    def count(response):
        if request.endpoint in endpoints and request.method == "GET" and response.status_code == 200:
            page, source = request.path, opened_from(request.headers)
            if source is not None and not current_user.is_authenticated:
                response.call_on_close(lambda: tally(page, source))
        return response


def summarise(rows: Iterable[Mapping[str, Any]], today: date) -> dict[str, Any]:
    """The tallies of the last DAYS_SHOWN days as the visits page shows them.
    A visit is a page opened from outside the site, so going from one page here
    to another opens a page without adding a visit."""
    week = today - timedelta(days=6)
    days: dict[date, dict[str, int]] = defaultdict(lambda: {"visits": 0, "opened": 0})
    pages: dict[str, dict[str, int]] = defaultdict(lambda: {"week": 0, "month": 0, "visits": 0})
    sources: dict[str, dict[str, int]] = defaultdict(lambda: {"week": 0, "month": 0})
    for row in rows:
        day, views = row["day"], row["views"]
        visits = 0 if row["source"] == INSIDE else views
        recent = views if day >= week else 0
        days[day]["opened"] += views
        days[day]["visits"] += visits
        page = pages[row["page"]]
        page["week"] += recent
        page["month"] += views
        page["visits"] += visits
        if visits:
            sources[row["source"]]["week"] += recent
            sources[row["source"]]["month"] += views

    first = min(days, default=today)
    # Quiet days since counting began show as zero, not as gaps.
    shown = [today - timedelta(days=ago) for ago in range((today - first).days + 1)]

    def total(length: int) -> dict[str, int]:
        within = [days[day] for day in shown[:length]]
        return {figure: sum(day[figure] for day in within) for figure in ("visits", "opened")}

    return {
        "since": first,
        "totals": {"today": total(1), "week": total(7), "month": total(DAYS_SHOWN)},
        "days": [{"day": day, **days[day]} for day in shown],
        "pages": sorted(({"page": page, **figures} for page, figures in pages.items()),
                        key=lambda row: (-row["month"], row["page"])),
        "sources": sorted(({"source": source, **figures} for source, figures in sources.items()),
                          key=lambda row: (-row["month"], row["source"])),
    }
