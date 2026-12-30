"""Many visitors at once: each answer is worked out once, and an exchange's allowance
is one for every process that draws on it."""
from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from data_collection.ratelimit import SharedRateLimiter
from web.cache import Memo, ResponseCache

PATH = "/api/venue-volume"


class Slow:
    """A storage read that says when it starts and ends when told to."""

    def __init__(self, app, monkeypatch):
        self.calls, self.begun, self.finish = 0, Event(), Event()
        store = app.extensions["read_storage"]
        self._read = store.venue_volume
        monkeypatch.setattr(store, "venue_volume", self)

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.begun.set()
        assert self.finish.wait(5)
        return self._read(*args, **kwargs)


@pytest.fixture
def slow(app, monkeypatch):
    return Slow(app, monkeypatch)


def test_visitors_at_once_wait_for_one_read(app, slow) -> None:
    with ThreadPoolExecutor(12) as visitors:
        asked = [visitors.submit(app.test_client().get, PATH) for _ in range(12)]
        assert slow.begun.wait(5)
        slow.finish.set()
        answers = [answer.result(5) for answer in asked]
    assert slow.calls == 1
    assert {answer.status_code for answer in answers} == {200}
    assert len({answer.data for answer in answers}) == 1


def test_an_answer_past_its_time_is_given_until_the_new_one_is_ready(app, slow, monkeypatch) -> None:
    clock = [1_000.0]
    monkeypatch.setattr("web.cache.time", lambda: clock[0])
    slow.finish.set()
    first = app.test_client().get(PATH)
    slow.begun.clear()
    slow.finish.clear()
    clock[0] += 31
    with ThreadPoolExecutor(1) as visitor:
        renewing = visitor.submit(app.test_client().get, PATH)
        assert slow.begun.wait(5)
        meanwhile = app.test_client().get(PATH)              # does not wait for it
        slow.finish.set()
        assert renewing.result(5).headers["X-Overseer-Cache"] == "MISS"
    assert (meanwhile.headers["X-Overseer-Cache"], meanwhile.data) == ("HIT", first.data)
    assert app.test_client().get(PATH).headers["Age"] == "0"
    assert slow.calls == 2


def test_a_failed_read_leaves_the_next_visitor_free_to_try(app, monkeypatch) -> None:
    app.config["PROPAGATE_EXCEPTIONS"] = False
    store = app.extensions["read_storage"]
    with monkeypatch.context() as patch:
        patch.setattr(store, "venue_volume", lambda *a, **k: 1 / 0)
        assert app.test_client().get(PATH).status_code == 500
    assert app.test_client().get(PATH).status_code == 200


def test_only_one_worker_has_the_claim_to_an_answer(tmp_path) -> None:
    ours, theirs = ResponseCache(str(tmp_path)), ResponseCache(str(tmp_path))
    claim = ours.claim("key")
    assert claim is not None and theirs.claim("key") is None
    assert (another := theirs.claim("another")) is not None
    os.close(claim)
    assert (freed := theirs.claim("key")) is not None
    os.close(another)
    os.close(freed)


def test_a_page_figure_is_worked_out_once_for_everyone_waiting() -> None:
    memo, calls, begun, finish = Memo(60), [], Event(), Event()

    def compute() -> int:
        calls.append(1)
        begun.set()
        assert finish.wait(5)
        return len(calls)

    with ThreadPoolExecutor(8) as visitors:
        waiting = [visitors.submit(memo.get, "BTC", compute) for _ in range(8)]
        assert begun.wait(5)
        finish.set()
        assert [figure.result(5) for figure in waiting] == [1] * 8


async def test_processes_draw_on_one_allowance(tmp_path) -> None:
    # A bucket of three that hardly refills: what one takes the other cannot have.
    ours, theirs = (SharedRateLimiter(str(tmp_path / "exchange"), rate=0.001, capacity=3) for _ in range(2))
    await ours.acquire(2)
    await asyncio.wait_for(theirs.acquire(1), 1)
    for limiter in (ours, theirs):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(limiter.acquire(1), 0.05)
    await asyncio.wait_for(SharedRateLimiter(str(tmp_path / "another"), rate=0.001, capacity=3).acquire(3), 1)
