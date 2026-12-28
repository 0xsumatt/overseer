"""The Telegram bot people set their own alerts with.

The scheduler asks Telegram what has been sent to the bot (long polling), so
nothing here is open to the internet. All that is kept about a person is their
rows in telegram_alerts (migration 027): a chat ID and what they asked for. What
they write is answered and dropped, and neither it, their name nor the ID is
ever logged.

A tap, a typed message and a link from the site all say the same words, such as
"gap nvda 10", so nothing about a conversation has to be remembered.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from core.execution_history import history_assets
from core.symbols import SymbolRegistry
from data_collection.http import HttpClient, HttpError
from data_collection.ratelimit import RateLimiter
from scheduler.jobs import JobOutcome, _record_and_alert
from scheduler.notify import DiscordNotifier
from storage.writers import Storage

log = logging.getLogger("overseer.telegram")

MESSAGE_LIMIT = 4096            # characters Telegram takes in one message
POLL_SECONDS = 25               # how long Telegram holds a question open for something to happen
RETRY_SECONDS = 30
MAX_ALERTS = 20                 # a chat
ANSWER_BURST = 20               # to one chat at once, then one a second, which is Telegram's limit
LEVELS = (5, 10, 25, 50)        # bps left after costs, offered as buttons; nobody can ask for less than the first
GONE = ("blocked by the user", "user is deactivated")   # Telegram's reasons for refusing for good

Buttons = Sequence[Sequence[dict[str, str]]]
Screen = tuple[str, Buttons]    # a message and the buttons under it


@dataclass(frozen=True, slots=True)
class Kind:
    """Something people can be told about."""

    name: str
    question: str
    promise: str


KINDS = {
    "gap": Kind(
        "price gap",
        "How much should be left after the cost of trading it?",
        "You'll get a message when that much is left after costs. Prices are read every five minutes, so a gap "
        "can be gone before you act on it. Stocks that look to be paying a dividend are left out.",
    ),
    "funding": Kind(
        "funding payment",
        "How much should one payment leave after the cost of opening and closing the trade?",
        "You'll get a message five minutes before a payment that big. Most days have none. Prices soon give a "
        "payment back, so close within a couple of minutes, and leave some room. Stocks that look to be paying "
        "a dividend are left out.",
    ),
}


def _button(text: str, says: str) -> dict[str, str]:
    return {"text": text, "callback_data": says}


def _named(kind: str, asset: str) -> str:
    return f"{asset or 'Any'} {KINDS[kind].name}"


def _described(kind: str, asset: str, level: float) -> str:
    return f"{_named(kind, asset)}, {level:g} bps"


def _said(asset: str) -> str:
    return asset.lower() or "any"


ANOTHER = _button("Set another", "start")
MENU: Screen = (
    "Get a message when something unusual happens between exchanges.\n\n"
    "<b>Price gaps</b>: one exchange's price moves far enough from its usual place to cover the cost of "
    "trading the difference.\n"
    "<b>Funding payments</b>: a single payment is worth more than the trade that collects it.\n\n"
    "We keep your chat ID and your alerts, nothing else. /stop deletes them.",
    [[_button("Price gaps", "gap"), _button("Funding payments", "funding")], [_button("Your alerts", "alerts")]],
)
NONE: Screen = ("You have no alerts, so we keep nothing about you.", [[_button("Set one", "start")]])
STOPPED: Screen = (
    "Done: your alerts and chat ID are deleted. Our encrypted backups drop them within six months.\n\n"
    "/start sets up new ones.", ())
FAILED: Screen = ("That didn't work. Try again in a minute.", ())

# What people see before they press Start, on the bot's profile, and in its menu.
DESCRIPTION = (
    "Get a message when perp prices pull apart between exchanges, or a funding payment is worth more than the "
    "trade that collects it. From dashboard.overseer.so.\n\n"
    "No account. We keep your chat ID and the alerts you choose, nothing else, and /stop deletes them.\n\n"
    "Market data, not advice."
)
ABOUT = "Alerts for unusual price gaps and funding payments between exchanges, from dashboard.overseer.so"
COMMANDS = (("start", "Set an alert"), ("alerts", "Your alerts"), ("stop", "Delete everything kept about you"))


def _which_kind(asset: str) -> Screen:
    return f"<b>{asset or 'Any asset'}</b>\nWhich alert?", [
        [_button(kind.name.capitalize(), f"{key} {_said(asset)}") for key, kind in KINDS.items()]]


def _which_level(kind: str, asset: str) -> Screen:
    return (
        f"<b>{_named(kind, asset)}</b>\n{KINDS[kind].question} 10 bps is $10 on $10K each side.\n\n"
        f"You can also type one, from {LEVELS[0]} up: {kind} {_said(asset)} 15",
        [[_button(f"{level} bps", f"{kind} {_said(asset)} {level}") for level in LEVELS]],
    )


def _words(text: str) -> list[str]:
    """What a message, a button or a link says: "/start gap_nvda" is gap, nvda."""
    words = re.findall(r"[a-z0-9.]+", text.lower())
    return words[1:] if words[:1] == ["start"] else words


def _level(word: str) -> float | None:
    """A level someone typed: 15, 12.5 or 15bps."""
    found = re.match(r"\d+(\.\d+)?", word)
    level = float(found[0]) if found else 0.0
    return level if LEVELS[0] <= level <= 10_000 else None


class Telegram:
    """Telegram's Bot API: https://core.telegram.org/bots/api. A refusal is
    raised as an HttpError with Telegram's reason in its body."""

    def __init__(self, token: str, http: HttpClient | None = None, api: str = "https://api.telegram.org") -> None:
        self._url = f"{api}/bot{token}"
        # A bot may send about 30 messages a second.
        self._http = http or HttpClient(limiter=RateLimiter.per_second(25), max_retries=2,
                                        read_timeout=POLL_SECONDS + 10)

    async def call(self, method: str, **parameters: Any) -> Any:
        return (await self._http.post_json(f"{self._url}/{method}", json=parameters))["result"]

    async def aclose(self) -> None:
        await self._http.aclose()


def _content(text: str, buttons: Buttons) -> dict[str, Any]:
    content = {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    return content | {"reply_markup": {"inline_keyboard": buttons}} if buttons else content


class AlertBot:
    """Answers what people send the bot, and delivers their alerts."""

    def __init__(self, telegram: Telegram, storage: Storage, registry: SymbolRegistry) -> None:
        self._telegram = telegram
        self._storage = storage
        # What people call each asset -> its id, crypto first; '' is every asset.
        captured = sorted(history_assets(registry), key=lambda asset: registry.metadata(asset).family != "crypto")
        self._assets = {"any": ""} | {asset.lower(): asset for asset in captured}
        self._owed: dict[int, float] = {}

    async def send(self, chat_id: int, text: str, buttons: Buttons = ()) -> None:
        """Someone who has blocked the bot, or closed their account, is forgotten.
        Telegram also refuses for reasons of its own, which must not delete anyone."""
        try:
            await self._telegram.call("sendMessage", chat_id=chat_id, **_content(text, buttons))
        except HttpError as error:
            if error.status != 403 or not any(reason in error.body for reason in GONE):
                raise
            await self._storage.forget_chat(chat_id)

    async def _edit(self, chat_id: int, message_id: int, screen: Screen) -> bool:
        """Whether the message now shows the screen: one its owner has deleted cannot."""
        try:
            await self._telegram.call("editMessageText", chat_id=chat_id, message_id=message_id, **_content(*screen))
        except HttpError as error:
            if error.status != 400:
                raise
            return "not modified" in error.body
        return True

    # -- what people ask --------------------------------------------------------------

    def _which_asset(self, kind: str) -> Screen:
        any_asset, *assets = [_button(asset or "Any asset", f"{kind} {said}") for said, asset in self._assets.items()]
        return f"<b>{KINDS[kind].name.capitalize()}s</b>\nOn which asset?", [
            [any_asset], *(assets[at:at + 4] for at in range(0, len(assets), 4))]

    async def _listed(self, chat_id: int) -> Screen:
        alerts = await self._storage.chat_alerts(chat_id)
        if not alerts:
            return NONE
        return "<b>Your alerts</b>\nTap one to delete it.", [
            *([_button(f"\u2715 {_described(*alert)}", f"off {alert['kind']} {_said(alert['asset'])}")]
              for alert in alerts), [ANOTHER]]

    async def _save(self, chat_id: int, kind: str, asset: str, level: float) -> Screen:
        if await self._storage.save_chat_alert(chat_id, kind, asset, level, MAX_ALERTS):
            return (f"Saved: <b>{_described(kind, asset, level)}</b>\n\n{KINDS[kind].promise}\n\n"
                    "You'll hear about an asset once a day at most, unless what it leaves doubles.",
                    [[ANOTHER, _button("Your alerts", "alerts")]])
        return f"{MAX_ALERTS} alerts is the most a chat can have. Delete one first.", (await self._listed(chat_id))[1]

    async def _answer(self, chat_id: int, words: list[str]) -> Screen:
        match words:
            case ["stop"]:
                await self._storage.forget_chat(chat_id)
                return STOPPED
            case ["alerts" | "stop", *_]:            # "stop nvda" is not "delete everything"
                return await self._listed(chat_id)
            case ["off", kind, asset]:
                await self._storage.delete_chat_alert(chat_id, kind, self._assets.get(asset, asset.upper()))
                return await self._listed(chat_id)
            case [kind] if kind in KINDS:
                return self._which_asset(kind)
            case [kind, said, *rest] if kind in KINDS and said in self._assets:
                level, asset = _level(rest[0]) if rest else None, self._assets[said]
                return await self._save(chat_id, kind, asset, level) if level else _which_level(kind, asset)
            case [said, *_] if said in self._assets:
                return _which_kind(self._assets[said])
        return MENU

    def _flooding(self, chat_id: int) -> bool:
        """Whether a chat asks for more than Telegram lets a bot answer. A flood
        answered in full would keep everyone behind it waiting."""
        now = time.monotonic()
        # Chat -> when it is owed nothing more: each answer adds a second.
        self._owed = {chat: until for chat, until in self._owed.items() if until > now}
        until = self._owed.get(chat_id, now) + 1
        if until > now + ANSWER_BURST:
            return True
        self._owed[chat_id] = until
        return False

    async def handle(self, update: Mapping[str, Any]) -> None:
        """Answer one thing Telegram says happened: a message, a tapped button, or
        someone blocking the bot."""
        if change := update.get("my_chat_member"):
            if change["new_chat_member"]["status"] == "kicked":
                await self._storage.forget_chat(change["chat"]["id"])
            return
        tap = update.get("callback_query")
        message = tap.get("message") if tap else update.get("message")
        if not message or message["chat"]["type"] != "private" or self._flooding(message["chat"]["id"]):
            return
        chat_id = message["chat"]["id"]
        if tap:
            # Stops the button's spinner, unless the tap waited out a restart.
            with contextlib.suppress(HttpError):
                await self._telegram.call("answerCallbackQuery", callback_query_id=tap["id"])
        try:
            screen = await self._answer(chat_id, _words(tap["data"] if tap else message.get("text", "")))
        except Exception:
            log.exception("a request to the bot failed")
            screen = FAILED
        if not (tap and await self._edit(chat_id, message["message_id"], screen)):
            await self.send(chat_id, *screen)

    # -- staying in touch with Telegram ----------------------------------------------

    async def _introduce(self) -> None:
        try:
            await self._telegram.call("setMyCommands", commands=[
                {"command": command, "description": does} for command, does in COMMANDS])
            await self._telegram.call("setMyDescription", description=DESCRIPTION)
            await self._telegram.call("setMyShortDescription", short_description=ABOUT)
            log.info("telegram bot: answering as @%s", (await self._telegram.call("getMe"))["username"])
        except Exception as error:
            log.warning("telegram bot: could not introduce itself: %r", error)

    async def run(self, notifier: DiscordNotifier, state: dict[str, str]) -> None:
        """Answer people until cancelled, reporting each round as a job. Telegram
        repeats what it was not told had been handled, so a restart loses nothing."""
        await self._introduce()
        offset = 0
        while True:
            ran_at, error, updates = datetime.now(timezone.utc), None, []
            try:
                updates = await self._telegram.call(
                    "getUpdates", offset=offset, timeout=POLL_SECONDS,
                    allowed_updates=["message", "callback_query", "my_chat_member"])
            except Exception as problem:
                error = repr(problem)
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    await self.handle(update)
                except Exception:
                    log.exception("an answer from the bot failed")
            _record_and_alert(JobOutcome("telegram:bot", "fail" if error else "ok", len(updates), 0, error, ran_at),
                              self._storage, notifier, state)
            if error:
                await asyncio.sleep(RETRY_SECONDS)
