"""Stand-ins for the network, shared by the tests."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from types import SimpleNamespace

from core.symbols import SymbolRegistry, read_symbols
from data_collection.execution import ExecutionDepth
from data_collection.execution_reader import ExecutionReader


def undated_registry() -> SymbolRegistry:
    """symbols.toml without its dividends by hand (`ex_dates`), which would make a
    test depend on the day it runs."""
    registry = read_symbols("symbols.toml").registry
    registry._metadata.update({asset: replace(entry, ex_dates=()) for asset, entry in registry._metadata.items()})
    return registry


class FakeHTTP:
    """Answers as HttpClient would. `responses` is a list, given in order, or a
    dict whose first key that is the `type` sent or part of the URL answers. An
    answer can be an exception to raise or a function of what was sent."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []   # (url, what was sent)
        self.pauses = []
        self.closed = False

    async def get_json(self, url, *, params=None, json=None, **_):
        sent = params or json or {}
        self.calls.append((url, sent))
        if isinstance(self.responses, list):
            answer = self.responses.pop(0)
        else:
            key = next((key for key in self.responses if key == sent.get("type") or key in url), None)
            assert key is not None, f"unexpected request: {url} {sent}"
            answer = self.responses[key]
        if isinstance(answer, Exception):
            raise answer
        return answer(sent) if callable(answer) else answer

    post_json = get_json

    def pause(self, seconds):
        self.pauses.append(seconds)

    async def aclose(self):
        self.closed = True


class FakeNotifier:
    def __init__(self):
        self.messages, self.channels, self.failures = [], [], []

    async def digest(self, text, channel=None):
        self.messages.append(text)
        self.channels.append(channel)

    def failure(self, job_id, error):
        self.failures.append(job_id)

    def recovery(self, job_id, fetched, new_rows):
        self.messages.append(f"recovered {job_id}")


def depth_provider(http):
    """ExecutionDepth with every venue answering through `http`."""
    return ExecutionDepth(defaultdict(lambda: http))


def offline_reader(fetch, fx=None):
    """A reader whose venues answer through fetch(venue, symbol) and whose FX is
    down unless given."""
    reader = ExecutionReader()
    reader._provider = SimpleNamespace(fetch=fetch)
    reader._clients = {"fx": fx or FakeHTTP({})}
    return reader
