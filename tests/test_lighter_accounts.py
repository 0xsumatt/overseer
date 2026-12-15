from __future__ import annotations

import pytest

from data_collection.http import HttpError
from scheduler.jobs import LIGHTER_ACCOUNTS_PER_RUN, resolve_lighter_accounts


class FakeStorage:
    def __init__(self, pending: list[str]) -> None:
        self.pending = pending
        self.written: list[tuple[str, str | None]] = []

    async def unresolved_lighter_accounts(self, since, limit: int) -> list[str]:
        return self.pending[:limit]

    async def write_lighter_accounts(self, rows) -> None:
        self.written.extend(rows)


class FakeScraper:
    """Answers each account with its address, None (unknown to Lighter) or an error."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def fetch_account_address(self, account: str) -> str | None:
        self.asked.append(account)
        answer = self.answers[account]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.mark.asyncio
async def test_found_and_unknown_accounts_are_stored_and_failed_lookups_left_for_next_run() -> None:
    storage = FakeStorage(["1", "2", "3"])
    scraper = FakeScraper({"1": "0xabc", "2": None, "3": HttpError(500, "server error")})

    outcome = await resolve_lighter_accounts(scraper, storage)

    # "2" is stored without an owner so it is not asked again; "3" is not stored.
    assert storage.written == [("1", "0xabc"), ("2", None)]
    assert outcome.status == "ok" and outcome.new_rows == 2
    assert outcome.error.startswith("partial: 3:")


@pytest.mark.asyncio
async def test_every_lookup_failing_fails_the_job() -> None:
    storage = FakeStorage(["1", "2"])
    scraper = FakeScraper({"1": HttpError(500, "server error"), "2": HttpError(429, "rate limited")})

    outcome = await resolve_lighter_accounts(scraper, storage)

    assert outcome.status == "fail" and storage.written == []


@pytest.mark.asyncio
async def test_a_run_stays_within_its_share_of_lighters_rate_limit() -> None:
    accounts = [str(i) for i in range(LIGHTER_ACCOUNTS_PER_RUN * 3)]
    scraper = FakeScraper(dict.fromkeys(accounts, "0x1"))

    await resolve_lighter_accounts(scraper, FakeStorage(accounts))

    assert len(scraper.asked) == LIGHTER_ACCOUNTS_PER_RUN
