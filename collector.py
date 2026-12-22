"""
Prediction market data collector.

Collects the price history of every outcome in a Polymarket event and saves
it as a time-series table: one row per timestamp, one column per outcome.

Usage:
    python collector.py <event-slug> [<event-slug> ...] [--fidelity 60]
                        [--output-dir output] [--format xlsx|csv]

Example:
    python collector.py elon-musk-of-tweets-october-13-october-20-2026
"""

import argparse
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

GAMMA_API = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"

# Grain used when finer data is no longer kept for an older market.
FALLBACK_BUCKET_SECONDS = 3 * 3600

# Keep collecting for 4 hours after the official end date, while the
# market is still trading and settling.
END_BUFFER_SECONDS = 4 * 3600

# A healthy event's outcome prices are probabilities and should sum to about 1.
PRICE_SUM_TOLERANCE = 0.10

log = logging.getLogger("collector")


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------

def make_session() -> requests.Session:
    """HTTP session that retries on rate limits and temporary server errors."""
    retry = Retry(
        total=5,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def get_event(session: requests.Session, slug: str) -> dict:
    """Event metadata, including its list of markets (one per outcome)."""
    response = session.get(f"{GAMMA_API}/events", params={"slug": slug}, timeout=30)
    response.raise_for_status()
    events = response.json()
    if not events:
        raise ValueError(f"No event found for slug '{slug}'")
    return events[0]


def _fetch_pages(session: requests.Session, params: dict) -> list[dict]:
    """All pages of /v2/prices-history for the given parameters."""
    points, cursor = [], None
    while True:
        page_params = dict(params, cursor=cursor) if cursor else params
        response = session.get(f"{DATA_API}/v2/prices-history", params=page_params, timeout=30)
        response.raise_for_status()
        body = response.json()
        points.extend(body.get("data", []))
        cursor = (body.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return points


def get_price_history(session: requests.Session, token_id: str,
                      start_ts: int, end_ts: int) -> list[dict]:
    """
    Price history for one outcome token, as a list of {'timestamp', 'price', ...}.

    The server picks the finest grain it still keeps for this window. Fine grains
    are only kept for a few weeks or months, so for older markets this falls back
    to the 3-hour series, which is kept permanently.
    """
    params = {"token_id": token_id, "start": start_ts, "end": end_ts}
    points = _fetch_pages(session, params)
    if not points:
        points = _fetch_pages(session, dict(params, bucket_seconds=FALLBACK_BUCKET_SECONDS))
        if points:
            log.info("Token %s...: only 3-hour data is still available", token_id[:12])
    return points


# ----------------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------------

def parse_timestamp(value: str) -> int:
    """ISO date string from the API to a UTC unix timestamp."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def outcome_label(question: str) -> str | None:
    """
    Short outcome label from a market question, e.g.
    'Will ... post 240-259 tweets ...?' -> '240-259', '500+' or '<20'.
    Returns None for questions that are not range outcomes.
    """
    if match := re.search(r"(\d+)\s*-\s*(\d+)", question):
        return f"{match.group(1)}-{match.group(2)}"
    if match := re.search(r"(\d+)\+", question):
        return f"{match.group(1)}+"
    if match := re.search(r"<\s*(\d+)", question):
        return f"<{match.group(1)}"
    return None


def yes_token_id(market: dict) -> str:
    """Id of the market's 'Yes' outcome token (older and newer market formats)."""
    ids = market.get("clobTokenIds") or market.get("positionIds")
    if isinstance(ids, str):
        ids = json.loads(ids)
    return str(ids[0])


def outcome_sort_key(label: str) -> int:
    """Order outcomes from lowest to highest: '<20', '20-39', ..., '500+'."""
    if label.startswith("<"):
        return -1
    if label.endswith("+"):
        return 10**9
    return int(label.split("-")[0])


# ----------------------------------------------------------------------------
# Collection
# ----------------------------------------------------------------------------

def collect_event(session: requests.Session, slug: str, fidelity: int) -> pd.DataFrame:
    """All outcome prices of one event, in long format: time, outcome, price."""
    event = get_event(session, slug)
    rows = []

    for market in event["markets"]:
        label = outcome_label(market["question"])
        if label is None:
            log.info("Skipping market with no range in its question: %s", market["question"])
            continue

        yes_token = yes_token_id(market)
        start_ts = parse_timestamp(market["startDate"])
        end_ts = parse_timestamp(market["endDate"]) + END_BUFFER_SECONDS

        history = get_price_history(session, yes_token, start_ts, end_ts)
        if not history:
            log.info("Skipping %s: no trades", label)
            continue

        # Resample to one price per period: the last price seen in each period.
        series = pd.Series(
            [point["price"] for point in history],
            index=pd.to_datetime([point["timestamp"] for point in history], unit="s"),
        ).sort_index()
        series = series.resample(f"{fidelity}min").last().dropna()

        rows.extend({"time": time, "outcome": label, "price": price}
                    for time, price in series.items())

    if not rows:
        raise ValueError(f"No price data found for event '{slug}'")
    return pd.DataFrame(rows)


def to_wide(prices: pd.DataFrame) -> pd.DataFrame:
    """One row per timestamp, one column per outcome, plus a price_sum check column."""
    wide = prices.pivot_table(index="time", columns="outcome", values="price", aggfunc="last")
    wide = wide[sorted(wide.columns, key=outcome_sort_key)]
    wide.columns.name = None
    wide["price_sum"] = wide.sum(axis=1, min_count=1)
    return wide


def check_quality(wide: pd.DataFrame, slug: str) -> None:
    """Warn if outcome prices drift far from summing to 1."""
    median_sum = wide["price_sum"].median()
    if abs(median_sum - 1) > PRICE_SUM_TOLERANCE:
        log.warning("%s: outcome prices sum to %.2f on median (expected about 1)",
                    slug, median_sum)
    else:
        log.info("%s: quality check passed (median price sum %.2f)", slug, median_sum)


def save(wide: pd.DataFrame, path: Path, file_format: str) -> None:
    if file_format == "csv":
        wide.to_csv(path)
    else:
        wide.to_excel(path)


# ----------------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Collect price history for Polymarket events.")
    parser.add_argument("slugs", nargs="+", help="event slug(s), as in the Polymarket event URL")
    parser.add_argument("--fidelity", type=int, default=60, help="minutes between points in the output (default 60)")
    parser.add_argument("--output-dir", default="output", help="folder for the output files")
    parser.add_argument("--format", choices=["xlsx", "csv"], default="xlsx", dest="file_format")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    session = make_session()

    for slug in args.slugs:
        try:
            wide = to_wide(collect_event(session, slug, args.fidelity))
        except (requests.RequestException, ValueError) as error:
            log.error("%s: %s", slug, error)
            continue

        check_quality(wide, slug)
        path = output_dir / f"{slug}.{args.file_format}"
        save(wide, path, args.file_format)
        log.info("%s: saved %d rows x %d outcomes to %s",
                 slug, len(wide), wide.shape[1] - 1, path)


if __name__ == "__main__":
    main()
