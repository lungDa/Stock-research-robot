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

### Historical slippage check

The shadow report retains its zero-slippage result and reports net TWD at 5
and 10 basis points per side for each identical signal. Buy prices move up and
sell prices down. Fees and tax are recalculated at the stressed prices. These
are continuous price stress scenarios, without tick rounding or market depth.

The March 2024 TSMC check uses the [pinned 2330 five-minute archive](https://raw.githubusercontent.com/voidful/tw_stocker/facb2be933a312204f059428e4b7f6ed0a2aa822/data/2330.csv)
and [TWSE March daily observations](https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=20240301&stockNo=2330&response=json).
Save both responses locally and run
`python -m scripts.check_intraday_slippage 2330.csv twse_march.json`.
The official reference response used here had SHA-256
`c6e4ad324f3c87dfb4ec76059d09635fa9e38eb06b06cea61e85ecb6b1828de2`.
The script verifies archive bytes, the opening price, daily price bounds and
interval continuity. It uses 09:05–13:25 Taipei and excludes the opening bar
and closing auction. Daily checks do not authenticate individual volume prints.

18 of 21 sessions qualified (936 bars). March 14 and 28 failed the daily
price check, and March 19 had an incomplete or duplicated interval. Fifteen
completed simulated round trips produced gross TWD 3,000 and net TWD
-63,890 / -75,312.50 / -86,727 at 0 / 5 / 10 bps per side, respectively.
One signal lacked a following bar. This one-symbol sample is descriptive.
