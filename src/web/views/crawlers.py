"""What search engines ask a site for: which pages it has, and which to leave
alone."""

from __future__ import annotations

from flask import Blueprint, Response, current_app, render_template, url_for

from web.views.assets import asset_slugs

bp = Blueprint("crawlers", __name__)

PUBLIC_PAGES = (
    "assets.index", "pages.dashboard", "price_gaps.table", "pages.funding", "pages.execution", "pages.depth",
    "pages.margin", "pages.basis", "pages.flow", "pages.large_trades", "pages.wallets", "pages.positions",
    "pages.about",
)
# What web/visits.py tallies.
COUNTED_PAGES = frozenset({*PUBLIC_PAGES, "assets.asset"})


@bp.get("/robots.txt")
def robots():
    # /api/ stays open to crawlers: the live tools are blank to one that may
    # not load their data. Its answers are marked noindex instead (web app).
    rules = ["User-agent: *", "Disallow: /login", "Disallow: /logout", "Disallow: /health", "Disallow: /visits", "",
             f"Sitemap: {url_for('crawlers.sitemap', _external=True)}", ""]
    return Response("\n".join(rules), mimetype="text/plain")


@bp.get("/sitemap.xml")
def sitemap():
    pages = [url_for(endpoint, _external=True) for endpoint in PUBLIC_PAGES]
    pages += [url_for("assets.asset", slug=slug, _external=True)
              for slug in asset_slugs(current_app.extensions["symbols"])]
    return Response(render_template("sitemap.xml", pages=pages), mimetype="application/xml")
