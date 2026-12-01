# Day Trader Skill — Taiwan integration (phase 1)

Upstream: https://github.com/Jakeschincariol/day-trader-skill (MIT license).
This is an independent, Taiwan-market adaptation of the scanner/entry/risk concepts,
not a drop-in import of the upstream US-market tools.

## Included
- Pure, deterministic OHLCV signal evaluator: 20-bar breakout/breakdown with volume confirmation.
- Incomplete or malformed data rejected; no network calls or broker dependencies.
- Research-only output: `tradable: false` always.
- Unit tests for breakout, neutral, missing and invalid bars.

## Excluded / next steps
- No US ticker universe, Nasdaq sessions, SEC news or Alpaca broker integration.
- No connection to live quote feeds or current multifactor ranking yet.
- No day-trading order placement, auto-trading, or brokerage authorization.
- Add Taiwan-specific historical intraday feed, market calendar, backtest and
  fee-aware signal validation before enabling any paper order suggestion.
- Existing LINE recommendations and fundamental filters remain unchanged.

## V3 Shadow research snapshot

The research agent accepts an optional `intraday_replay` object with a Taiwan
symbol, source URL and 21–54 consecutive five-minute bars from one regular
session. Each bar carries the same symbol, timezone-aware interval end,
completed flag and OHLCV. The caller supplies the session calendar in the
research documents. The result includes the last bar time and a historical
replay label. Missing or inconsistent evidence produces INSUFFICIENT_DATA.
The replay does not affect factor scores, recommendations or order eligibility.
The source URL is a caller attribution. Live data ingestion and historical
performance validation remain open.

For ordinary stocks, the historical replay also evaluates each long breakout
using the following five-minute bar's open and close as hypothetical fills
for 1,000 shares. A final breakout awaits another completed bar. Zero-volume
execution bars are skipped. Each outcome reports gross P&L, both commissions,
sell tax and net TWD under the repository's standard stock paper-fee model.
This benchmark assumes zero slippage and does not model queue priority, depth,
day-trade tax discounts or actual fills. It does not open a paper account.
