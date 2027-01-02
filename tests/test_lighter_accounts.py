from __future__ import annotations

from types import SimpleNamespace

from data_collection.http import HttpError
from fakes import answering
from scheduler.jobs import LIGHTER_ACCOUNTS_PER_RUN, resolve_lighter_accounts


class FakeStorage:
    def __init__(self, pending: list[str]) -> None:
        self.pending = pending
        self.written: list[tuple[str, str | None]] = []

    async def unresolved_lighter_accounts(self, since, limit: int) -> list[str]:
        return self.pending[:limit]

    async def write_lighter_accounts(self, rows) -> None:
        self.written.extend(rows)


def lighter(answers: dict) -> SimpleNamespace:
    """Gives each account's address, None (unknown to Lighter) or an error."""
    return SimpleNamespace(fetch_account_address=answering(answers))


async def test_found_and_unknown_accounts_are_stored_and_failed_lookups_left_for_next_run() -> None:
    storage = FakeStorage(["1", "2", "3"])
    scraper = lighter({"1": "0xabc", "2": None, "3": HttpError(500, "server error")})

    outcome = await resolve_lighter_accounts(scraper, storage)

    # "2" is stored without an owner so it is not asked again; "3" is not stored.
    assert storage.written == [("1", "0xabc"), ("2", None)]
    assert outcome.status == "ok" and outcome.new_rows == 2
    assert outcome.error.startswith("partial: 3:")


async def test_every_lookup_failing_fails_the_job() -> None:
    storage = FakeStorage(["1", "2"])
    scraper = lighter({"1": HttpError(500, "server error"), "2": HttpError(429, "rate limited")})

    outcome = await resolve_lighter_accounts(scraper, storage)

    assert outcome.status == "fail" and storage.written == []


async def test_a_run_stays_within_its_share_of_lighters_rate_limit() -> None:
    accounts = [str(i) for i in range(LIGHTER_ACCOUNTS_PER_RUN * 3)]
    storage = FakeStorage(accounts)

    await resolve_lighter_accounts(lighter(dict.fromkeys(accounts, "0x1")), storage)

    assert len(storage.written) == LIGHTER_ACCOUNTS_PER_RUN
