"""How each exchange answers, minute by minute, from the scheduler's own requests
and connections (migration 028, `exchange_uptime`). An exchange's own status page,
where it has one, tells what it admits to and never how slowly it answered."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import median

from core.enums import Exchange
from core.models import UptimeMinute

# What a try came to. A refusal (HTTP 429) is our asking too much, not an outage.
ANSWERED, FAILED, REFUSED = "answered", "failed", "refused"


@dataclass(slots=True)
class _Tally:
    tries: Counter[str] = field(default_factory=Counter)     # by what they came to
    ms: list[float] = field(default_factory=list)            # each answer's


class Uptime:
    def __init__(self) -> None:
        self._tallies: defaultdict[tuple[Exchange, str, datetime], _Tally] = defaultdict(_Tally)

    def note(self, exchange: Exchange, kind: str, outcome: str, ms: float | None = None) -> None:
        """One try now: a request ('api'), or a look at an open connection
        ('stream'). `ms` is how long an answer took."""
        minute = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        tally = self._tallies[exchange, kind, minute]
        tally.tries[outcome] += 1
        if ms is not None and outcome == ANSWERED:
            tally.ms.append(ms)

    def finished(self, now: datetime) -> list[UptimeMinute]:
        """Every minute that has ended and is not yet forgotten."""
        return [
            UptimeMinute(exchange, kind, minute, t.tries.total(), t.tries[FAILED], t.tries[REFUSED],
                         median(t.ms) if t.ms else None, max(t.ms, default=None))
            for (exchange, kind, minute), t in self._tallies.items()
            if minute < now.replace(second=0, microsecond=0)
        ]

    def forget(self, stored: Sequence[UptimeMinute]) -> None:
        for row in stored:
            del self._tallies[row.exchange, row.kind, row.ts]
