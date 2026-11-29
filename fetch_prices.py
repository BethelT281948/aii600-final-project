"""Download PJM's hourly day-ahead and real-time LMPs for the PJM-RTO aggregate.

    python -I fetch_prices.py

Needs a PJM Data Miner 2 API key in .env at the project root, one line:

    PJM_API_KEY=your-key-here

.env is git-ignored. Writes data/pjm_prices.csv and prints its SHA-256.
PJM's terms forbid redistributing Data Miner data, so the file goes only on
the `data` release of the private repository, never on a public one.

Data Miner archives LMPs older than 731 days (Data Miner 2 API Guide, section V).
Archived requests must stay inside one UTC calendar year and cannot filter on
pnode_id, so for those years we request every pnode of type ZONE and keep
PJM-RTO here. Each request is cached in data/raw/pjm_prices/, so a rerun
resumes where it stopped.
"""

import gzip
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "pjm_prices.csv"
CACHE = ROOT / "data" / "raw" / "pjm_prices"

API = "https://api.pjm.com/api/v1/{feed}"
USER_AGENT = "aii600-course-project"

START = datetime(2016, 1, 1, 5)  # 1 Jan 2016 00:00 EST, in UTC
END = datetime(2026, 11, 1, 4)   # 1 Nov 2026 00:00 EDT, in UTC (exclusive)

PNODE_ID = 1          # PJM-RTO, the load-weighted price for all of PJM
ARCHIVE_TYPE = "ZONE"  # pnode type that includes PJM-RTO, for archived years
ARCHIVE_DAYS = 731
ROWS_PER_PAGE = 50_000  # Data Miner 2's maximum
SECONDS_BETWEEN_CALLS = 11  # non-members get about 6 requests a minute

FEEDS = {"da_hrl_lmps": "total_lmp_da", "rt_hrl_lmps": "total_lmp_rt"}


class ApiError(Exception):
    pass


def api_key():
    env = ROOT / ".env"
    if not env.exists():
        sys.exit("No .env file. Create one at the project root with PJM_API_KEY=...")
    for line in env.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "PJM_API_KEY" and value.strip():
            return value.strip().strip('"').strip("'")
    sys.exit(".env has no PJM_API_KEY line.")


def get(feed, params, key):
    url = API.format(feed=feed) + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={
        "Ocp-Apim-Subscription-Key": key,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": USER_AGENT,
    })
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except urllib.error.HTTPError as error:
            # Rate limited, or PJM's server timed out on a large archived page: wait and retry.
            if error.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(60 * (attempt + 1))
                continue
            raise ApiError(f"HTTP {error.code}: {error.read().decode('utf-8', 'replace')[:500]}")
    raise ApiError("rate limited five times in a row")


def utc_range(start, end):
    """Data Miner's range filter, from start to one minute before end."""
    last = end - timedelta(minutes=1)
    return f"{start:%m-%d-%Y %H:%M} to {last:%m-%d-%Y %H:%M}"


def chunks():
    """(start, end, archived) pieces: one UTC year at most, none across the archive cutoff."""
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = datetime(today.year, today.month, today.day) - timedelta(days=ARCHIVE_DAYS)
    # Stay a day clear of the rolling cutoff on each side; the two days between
    # are fetched one at a time and fall back to the archived form if needed.
    pieces, start = [], START
    while start < END:
        year_end = datetime(start.year + 1, 1, 1)
        if start < cutoff - timedelta(days=1):
            end = min(year_end, cutoff - timedelta(days=1), END)
            pieces.append((start, end, True))
        elif start < cutoff + timedelta(days=1):
            end = min(start.replace(hour=0) + timedelta(days=1), END)
            pieces.append((start, end, None))  # try standard, then archived
        else:
            end = min(year_end, start + timedelta(days=365), END)
            pieces.append((start, end, False))
        start = end
    return pieces


def fetch_piece(feed, column, start, end, archived, key):
    params = {
        "datetime_beginning_utc": utc_range(start, end),
        "row_is_current": "true",
        "rowCount": ROWS_PER_PAGE,
    }
    keep = ["datetime_beginning_utc", "datetime_beginning_ept", "pnode_id", column]
    if archived:
        params["type"] = ARCHIVE_TYPE  # archived requests take no pnode_id and no fields
    else:
        params["pnode_id"] = PNODE_ID
        params["fields"] = ",".join(keep)
    rows, start_row = [], 1
    while True:
        page = get(feed, {**params, "startRow": start_row}, key)
        time.sleep(SECONDS_BETWEEN_CALLS)
        items = page.get("items", [])
        rows.extend({k: item[k] for k in keep} for item in items if item["pnode_id"] == PNODE_ID)
        total = page.get("totalRows", len(items))
        start_row += len(items)
        if not items or start_row > total:
            break
    if not rows:
        raise ApiError(f"no PJM-RTO rows {utc_range(start, end)} (archived={archived})")
    return rows


def fetch_boundary(feed, column, start, end, key):
    """A piece near the rolling archive cutoff: try both forms, and halve it if it straddles the cutoff."""
    errors = []
    for mode in (False, True):
        try:
            return fetch_piece(feed, column, start, end, mode, key)
        except ApiError as error:
            errors.append(str(error))
    if end - start > timedelta(hours=1) and all("spans over archived" in e for e in errors):
        middle = start + timedelta(hours=(end - start) // timedelta(hours=2))
        return (fetch_boundary(feed, column, start, middle, key)
                + fetch_boundary(feed, column, middle, end, key))
    raise ApiError(errors[-1])


def fetch(feed, column, key):
    CACHE.mkdir(parents=True, exist_ok=True)
    frames = []
    for start, end, archived in chunks():
        path = CACHE / f"{feed}_{start:%Y%m%d%H}_{end:%Y%m%d%H}.csv"
        if not path.exists():
            try:
                if archived is None:
                    rows = fetch_boundary(feed, column, start, end, key)
                else:
                    rows = fetch_piece(feed, column, start, end, archived, key)
            except ApiError as error:
                sys.exit(f"{feed} {utc_range(start, end)}: {error}")
            pd.DataFrame(rows).to_csv(path, index=False)
            print(f"{feed} {start:%Y-%m-%d} to {end:%Y-%m-%d}: {len(rows)} hours")
        frames.append(pd.read_csv(path))
    return pd.concat(frames, ignore_index=True).drop(columns="pnode_id")


def main():
    key = api_key()
    da = fetch("da_hrl_lmps", FEEDS["da_hrl_lmps"], key)
    rt = fetch("rt_hrl_lmps", FEEDS["rt_hrl_lmps"], key)
    prices = da.merge(rt, on=["datetime_beginning_utc", "datetime_beginning_ept"], how="outer")
    prices = prices.rename(columns={
        "datetime_beginning_utc": "utc_begin",
        "datetime_beginning_ept": "ept_begin",
        "total_lmp_da": "lmp_da",
        "total_lmp_rt": "lmp_rt",
    })
    prices["utc_begin"] = pd.to_datetime(prices["utc_begin"])
    prices["ept_begin"] = pd.to_datetime(prices["ept_begin"])
    prices = prices.drop_duplicates("utc_begin").sort_values("utc_begin")
    prices.to_csv(OUT, index=False, lineterminator="\n")
    digest = hashlib.sha256(OUT.read_bytes()).hexdigest()
    missing = prices[["lmp_da", "lmp_rt"]].isna().sum().to_dict()
    print(f"data/pjm_prices.csv  {len(prices)} rows  missing {missing}  sha256 {digest}")


if __name__ == "__main__":
    main()
