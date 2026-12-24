"""Daily candles of every Upbit or Bithumb market, saved one CSV per market."""
from __future__ import annotations

from pathlib import Path

from lib.storage import write_candles_csv, write_market_manifest
from lib.upbit_collector import (
    DEFAULT_BATCH_SIZE, DEFAULT_PAUSE_SECONDS, EXCHANGE_BASE_URLS, collect_daily_candles, list_markets,
)


def has_candles(path: Path) -> bool:
    """True when the daily CSV exists and holds at least one data row."""
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8-sig") as handle:
        return sum(1 for _ in zip(range(2), handle)) >= 2


def collect(
    exchange: str,
    out_dir: Path,
    *,
    quote: str = "KRW",
    days: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    include_warnings: bool = True,
    markets_filter: set[str] | None = None,
    max_markets: int | None = None,
    new_markets_only: bool = False,
    log=print,
) -> dict[str, list[str]]:
    """Save per-market daily candles under out_dir/daily and the market list as out_dir/markets.csv.

    Returns the markets listed, downloaded (file written) and waiting (new market without a candle yet).
    """
    if new_markets_only and days is not None:
        raise ValueError("--new-markets-only downloads full histories; do not combine it with --days")
    base_url = EXCHANGE_BASE_URLS[exchange]
    daily_dir = out_dir / "daily"
    markets = list_markets(quote=quote, include_warnings=include_warnings, base_url=base_url)
    if markets_filter:
        markets = [market for market in markets if market.market in markets_filter]
    if max_markets is not None:
        markets = markets[:max_markets]

    write_market_manifest(out_dir / "markets.csv", markets)
    log(f"Found {len(markets)} {quote.upper()} markets")
    if new_markets_only:
        markets = [market for market in markets if not has_candles(daily_dir / f"{market.market}.csv")]
        log(f"New markets without saved candles: {len(markets)}")

    downloaded, waiting = [], []
    for idx, market in enumerate(markets, start=1):
        candles = collect_daily_candles(
            market=market,
            days=days,
            batch_size=batch_size,
            pause_seconds=pause_seconds,
            base_url=base_url,
        )
        if new_markets_only and not candles:
            waiting.append(market.market)
            log(f"[{idx}/{len(markets)}] {market.market}: no candle yet")
            continue
        row_count = write_candles_csv(daily_dir / f"{market.market}.csv", candles)
        downloaded.append(market.market)
        log(f"[{idx}/{len(markets)}] {market.market}: saved {row_count} rows")
    return {"downloaded": downloaded, "waiting": waiting}
