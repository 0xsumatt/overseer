"""The pictures that links to our pages show on X, Telegram, Discord and the like, drawn
from the pages' own figures in the site's colours (css/base.css) and fonts. A page without
one of its own has static/img/share.png."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from flask import Response, url_for

from core.formats import day, percent, usd_cost, utc_minute

if TYPE_CHECKING:
    from PIL import ImageDraw, ImageFont

WIDTH, HEIGHT = 1200, 630
LEFT, RIGHT = 60, WIDTH - 60
# X writes the page's title over the bottom left corner, on a phone from 520 down.
ROWS, FIRST_ROW, ROW_HEIGHT = 4, 324, 54

INK, LINE = "#151227", "#484667"
PEACH, BODY, DIM, FAINT = "#FFC9A5", "#DCE4FC", "#A9B8E8", "#959ECB"
GAIN, LOSS = "#9BEEAF", "#FF7D6E"
FONTS = Path(__file__).parent / "static/fonts"


def picture_url(endpoint: str, **values: str) -> str:
    """A picture's address, for a page to name. It changes every hour, because Telegram
    and Discord keep a picture for as long as its address stays the same."""
    return url_for(endpoint, at=f"{datetime.now(UTC):%Y%m%d%H}", _external=True, **values)


def picture_response(png: bytes) -> Response:
    return Response(png, mimetype="image/png", headers={"Cache-Control": "public, max-age=300"})


@cache
def _font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    """Plex Mono, or at 700 the Plex Sans of titles."""
    from PIL import ImageFont       # here, so that a server without it only lacks pictures

    if weight < 700:
        return ImageFont.truetype(FONTS / f"ibm-plex-mono-{weight}-latin.woff2", size)
    font = ImageFont.truetype(FONTS / "ibm-plex-sans-var-latin.woff2", size)
    font.set_variation_by_axes([weight])
    return font


def _fitted(text: str, font: ImageFont.FreeTypeFont, width: float) -> str:
    """As much of it as fits."""
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(f"{text}…") > width:
        text = text[:-1]
    return f"{text.rstrip()}…"


def _short(exchange: str) -> str:
    """There is no room to say what kind of exchange it is."""
    return exchange.removeprefix("hip3:")


def _picture(title: str, says: str, note: str, rows: Callable[[ImageDraw.ImageDraw], None]) -> bytes:
    """A PNG of our name, a title, what the rows say, the rows and a note under them."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (WIDTH, HEIGHT), INK)
    draw = ImageDraw.Draw(image)
    end = LEFT
    for letter in "OVERSEER":
        draw.text((end, 84), letter, PEACH, _font(36, 600), "lm")
        end += _font(36, 600).getlength(letter) + 4
    draw.rectangle((end + 2, 66, end + 19, 101), PEACH)
    draw.text((RIGHT, 84), "overseer.so", DIM, _font(28), "rm")
    draw.text((LEFT, 168), _fitted(title, _font(68, 700), RIGHT - LEFT), BODY, _font(68, 700), "lm")
    draw.text((LEFT, 240), says, DIM, _font(29), "lm")
    rows(draw)
    draw.text((RIGHT, 578), note, FAINT, _font(24), "rm")
    out = BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def cost_picture(asset: str, costs: Sequence[tuple[str, float]], at: datetime) -> bytes:
    """What opening and closing $10K of an asset usually costs, from (exchange, dollars),
    cheapest first."""
    shown = costs[:ROWS]
    dearest = shown[-1][1]

    def rows(draw: ImageDraw.ImageDraw) -> None:
        for index, (exchange, cost) in enumerate(shown):
            y, best = FIRST_ROW + index * ROW_HEIGHT, index == 0
            name = _font(31, 600 if best else 400)
            draw.text((LEFT, y), _fitted(_short(exchange), name, 240), BODY, name, "lm")
            draw.rectangle((316, y - 15, 316 + 664 * cost / dearest, y + 15), PEACH if best else LINE)
            draw.text((RIGHT, y), usd_cost(cost), PEACH if best else BODY, _font(31, 600), "rm")

    return _picture(f"{asset} perps", "What $10K usually costs to open and close, fees included",
                    f"{f'cheapest {ROWS} of ' if len(costs) > ROWS else ''}{len(costs)} exchanges, {day(at, year=True)}", rows)


def funding_picture(assets: int, widest: Sequence[tuple[str, tuple[str, float], tuple[str, float]]], at: datetime) -> bytes:
    """The assets whose funding differs most, from (asset, highest, lowest), each end an
    exchange and its rate a year in percent."""
    def rows(draw: ImageDraw.ImageDraw) -> None:
        for index, (asset, *ends) in enumerate(widest[:ROWS]):
            y = FIRST_ROW + index * ROW_HEIGHT
            draw.text((LEFT, y), _fitted(asset, _font(29, 600), 178), BODY, _font(29, 600), "lm")
            for x, (exchange, apr) in zip((248, 636), ends, strict=True):
                draw.text((x, y), _short(exchange), DIM, _font(29), "lm")
                draw.text((x + 346, y), percent(apr, 0, sign=True), GAIN if apr > 0 else LOSS if apr < 0 else DIM, _font(29), "rm")
            draw.text((RIGHT, y), percent(ends[0][1] - ends[1][1], 0), PEACH, _font(29, 600), "rm")

    return _picture(f"Funding rates on {assets} perps", "Where exchanges differ most, annualised",
                    f"{day(at, year=True)}, {utc_minute(at)}", rows)
