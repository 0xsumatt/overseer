"""Countries of IP addresses from DB-IP's free IP-to-Country Lite database
(CC BY 4.0: the site footer credits DB-IP).

`python -m core.geoip [path]` downloads the newest monthly release over the
database file (deploy/systemd/overseer-geoip.timer runs it monthly); a
CountryLookup notices the new file within RECHECK_SECONDS.
"""

from __future__ import annotations

import gzip
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import maxminddb

from core.config import settings

DOWNLOAD_URL = "https://download.db-ip.com/free/dbip-country-lite-{month}.mmdb.gz"
RECHECK_SECONDS = 60
# A release is built on the 1st of each month; past this, the timer has stopped.
STALE_AFTER = timedelta(days=45)


class CountryLookup:
    """The database at `path`, reopened when the file is replaced. A missing
    or unreadable file answers every lookup with None."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._reader: maxminddb.Reader | None = None
        self._mtime_ns: int | None = None
        self._checked = float("-inf")

    def _current(self) -> maxminddb.Reader | None:
        now = time.monotonic()
        if now - self._checked >= RECHECK_SECONDS:
            self._checked = now
            try:
                mtime_ns = os.stat(self.path).st_mtime_ns
            except OSError:
                self._reader = self._mtime_ns = None
            else:
                if mtime_ns != self._mtime_ns:
                    try:
                        self._reader = maxminddb.open_database(self.path)
                        self._mtime_ns = mtime_ns
                    except (OSError, maxminddb.InvalidDatabaseError):
                        self._reader = self._mtime_ns = None
        return self._reader

    def country(self, ip: str | None) -> str | None:
        """ISO 3166 code of `ip`'s country, or None when the database lacks the
        address (private ones included) or there is no database."""
        reader = self._current()
        if reader is None or not ip:
            return None
        try:
            record = reader.get(ip)
        except ValueError:      # not an IP address
            return None
        if not isinstance(record, dict):
            return None
        return (record.get("country") or {}).get("iso_code")

    def built(self) -> datetime | None:
        """When the loaded release was built; None without a database."""
        reader = self._current()
        if reader is None:
            return None
        return datetime.fromtimestamp(reader.metadata().build_epoch, timezone.utc)


def _months(now: datetime) -> list[str]:
    """This month's release, then last month's (this one appears on the 1st)."""
    first = now.replace(day=1)
    return [first.strftime("%Y-%m"), (first - timedelta(days=1)).strftime("%Y-%m")]


def _check(path: str) -> None:
    """A usable country database: it opens and places a well-known address."""
    with maxminddb.open_database(path) as reader:
        record = reader.get("8.8.8.8")
    if not (isinstance(record, dict) and (record.get("country") or {}).get("iso_code")):
        raise RuntimeError(f"{path} does not look like a country database")


def update(path: str, now: datetime | None = None) -> str:
    """Download the newest release and swap it in for `path` once it checks
    out; returns the release month."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    for month in _months(now or datetime.now(timezone.utc)):
        url = DOWNLOAD_URL.format(month=month)
        try:
            response = urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "overseer"}), timeout=120)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                continue
            raise
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=".dbip-")
        try:
            with response, os.fdopen(fd, "wb") as out, gzip.GzipFile(fileobj=response) as unzipped:
                shutil.copyfileobj(unzipped, out)
            _check(temporary)
            # Readable by the web workers whoever ran the update.
            os.chmod(temporary, 0o644)
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
        return month
    raise RuntimeError("DB-IP has no country release for this month or the last")


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else settings.geoip_db
    month = update(path)
    print(f"DB-IP country database {month} -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
