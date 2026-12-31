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

### Forward-period validation (2024 Q2)

Use the same archive and command with `--month 2024-04`, `2024-05` or
`2024-06` and the corresponding TWSE STOCK_DAY response (date YYYYMM01,
stockNo 2330). March remains the default. Signal rules, fees, holding period
and session filters were frozen before running the three additional months.

| Month | Accepted / reference sessions | Simulated round trips | Gross TWD | Net at 0 / 5 / 10 bps per side (TWD) |
|---|---:|---:|---:|---:|
| April | 14 / 20 | 7 | 2,000 | -30,237 / -35,740 / -41,243 |
| May | 22 / 22 | 18 | 2,000 | -86,165 / -101,214 / -116,256 |
| June | 19 / 19 | 15 | 0 | -81,127 / -94,981 / -108,820 |

Six April sessions failed interval continuity. Two signals lacked an execution
bar. No completed round trip was profitable after standard model costs.
These results describe one stock and 55 accepted sessions. Independent rolling
window calculations reproduced each month's trade count and net P&L.

TWSE monthly response SHA-256 (April through June):

- `9bee7d0f14b675c09d7fb576533ecc69d50d078f1717d330abe9d51a29196075`
- `08d2f22ff583bdecef09bdb49aefd7d9363959790bcb50b9446d2a2eda0b80b3`
- `9efaf6f6fb9962f5fa8d8aa3248dfb566df86089d9afff39b76084d715e47ace`

### Cross-symbol check (UMC, 2024 Q2)

Use `--symbol 2303` with the [pinned UMC archive](https://raw.githubusercontent.com/voidful/tw_stocker/facb2be933a312204f059428e4b7f6ed0a2aa822/data/2303.csv)
and TWSE STOCK_DAY responses for stockNo=2303 and dates 20240401, 20240501,
20240601. The input digest and TWSE title must match the selected stock.
Binary float quotes within TWD 0.00001 of a cent are snapped to the cent
before price comparisons. All Q2 TSMC results reproduced after this change.

| Month | Accepted / reference | Round trips | Gross TWD | Net at 0 / 5 / 10 bps per side (TWD) |
|---|---:|---:|---:|---:|
| April | 14 / 20 | 7 | -100 | -2,157 / -2,506.30 / -2,857.60 |
| May | 22 / 22 | 18 | 400 | -5,199 / -6,149.50 / -7,101 |
| June | 19 / 19 | 8 | 200 | -2,444 / -2,896.30 / -3,347.60 |

UMC passed the same 55 sessions as TSMC. One final-bar signal lacked a
following bar. All 33 completed scenarios lost money after fees at zero
slippage. The two stocks represent the same industry and quarter.

TWSE response SHA-256 (April through June):

- `f447982e2f559dcc51aa4a23dc189851f89caa55e76303814d738b73589ab827`
- `c2f6e52d4df22bfe4245b47a7d63e02e1dde537b01f56a7fd753791dbb5819e8`
- `8235f24ec3b6e7d4fb797d02f8bbf10b13f44bc8af89369439133ee428114b99`

### Cross-industry check (China Steel, 2024 Q2)

Run the same three reference months with `--symbol 2002 --daily`, the
[pinned China Steel archive](https://raw.githubusercontent.com/voidful/tw_stocker/facb2be933a312204f059428e4b7f6ed0a2aa822/data/2002.csv),
and TWSE STOCK_DAY responses for stockNo=2002. The optional accepted_days
output includes sessions without signals. Intersecting accepted dates across
2002, 2303 and 2330 gives 55 common sessions, with the same six April gaps.

| Symbol | Round trips | Total entry notional TWD | Gross TWD | Net TWD (0 bps) | Net / entry notional |
|---|---:|---:|---:|---:|---:|
| 2002 | 21 | 511,700 | 50 | -2,943 | -0.5751% |
| 2303 | 33 | 1,759,850 | 500 | -9,800 | -0.5569% |
| 2330 | 40 | 34,446,000 | 4,000 | -197,529 | -0.5734% |

Entry notional sums all simulated purchases and can count reused capital.
This ratio is a turnover-normalized result, not a portfolio holding-period
return. At 5 and 10 bps per side China Steel's net TWD was -3,454.725 and
-3,965.45. Two final-bar signals lacked a following execution interval.
TWSE reference SHA-256 (April, May, June):

- `e974987458be872fa74f63f1b40f1d6b91a0051df51c984c1a7feb92727a8a9f`
- `da740df2fc21fd0241a4a3d5ba0e91b09bb319e678cfc23e47c9352942ea05f2`
- `ddd1e49d2496a621ce2f668593e1e5987157ad61847b968914eda89d391d673a`

### Next-quarter validation (2024 Q3)

Run `python -m scripts.check_intraday_quarter INPUT_DIR 2024 3` with the
three pinned SYMBOL.csv archives and nine TWSE SYMBOL-YYYY-MM.json references
(STOCK_DAY, stockNo=SYMBOL, date=YYYYMM01). Rules, 1,000-share size, fees
and slippage assumptions are identical to Q2. All 63 reference sessions
qualified for all three stocks. Four final-bar signals had no execution bar.

| Stock | Round trips | Gross TWD | Net at 0 / 5 / 10 bps per side (TWD) |
|---|---:|---:|---:|
| 2002 | 19 | -250 | -2,732 / -3,157.725 / -3,581.45 |
| 2303 | 16 | -450 | -5,454 / -6,304.825 / -7,159.65 |
| 2330 | 50 | -12,000 | -291,624 / -339,368 / -387,077 |

Gross totals were negative for every stock in Q3 before fees. None of the 85
simulated round trips had positive net P&L even at zero slippage. These
results apply to the selected stocks, dates and single-bar exit.

TWSE input SHA-256 by stock (July, August, September respectively):

- 2002 `602f24799dcf917b725bb506e9f0cf0a70e8a5148c4973fbb92e8d5b3834b144`, `63a744711455dc1ef072d00eeabafd72ac32ca7b31287073c142751af264708f`, `c48bb7f600d3635acc3eda9156f63f89653629e31e107ea7894d784ea4ea99ac`
- 2303 `21cbdbddd6e8f9f45604ec7b7afd45395aa876938bf294c9f534bcc93281086e`, `ae1494ab91eb2fb49270f3eb4ee12aadb61281da5fbbf3cafbcd44cf9f4b3833`, `c83e810e5b9f001a7938fa84e1e229a79f0b697821dd85b107de87abd54a6578`
- 2330 `2b72d3d0a42687e08ee2b99ce675f14986507990ec9662ebf2a6ae7428d512c7`, `9346ed87dbc4454bcaf0d416bccfe340c985e437210b80d0052752f88f2284c5`, `864c5ed47d1356a7c4c784a5dd6b4380e7f585e1b5f4ccd887f8812effbeff91`

### Q4 prior-session, same-clock comparison

Run `python -m scripts.check_intraday_quarter INPUT_DIR 2024 4 --matched`
using the same archives and the nine October–December TWSE monthly responses.
For each completed breakout trade, compute the mean five-minute open-to-close
return of non-breakout intervals on *earlier* common dates in the same quarter,
stock and clock slot. Give each signal and its reference mean equal weight.
Net returns include standard model fees and sell tax with zero slippage.
An empty reference pool yields an unmatched signal, excluded from both means.
This is a descriptive comparison; reference intervals can be reused.

| Stock | Matched trades | Gross signal / reference (bps) | Net signal / reference (bps) | Net TWD |
|---|---:|---:|---:|---:|
| 2002 | 18 | -2.24 / -2.48 | -60.72 / -60.97 | -2,444 |
| 2303 | 28 | 3.91 / -0.57 | -54.57 / -59.08 | -6,909 |
| 2330 | 11 | 4.68 / -1.21 | -53.84 / -59.71 | -62,679 |

60 of 62 reference days qualified across all stocks. October 30 failed the
daily OHLC check for all three, and December 31 failed it for 2303.
All 57 completed signals had prior controls, two final-bar signals lacked an
execution interval, and one completed trade was profitable after costs.

### ATR stop/target research (exit phase 02)

Ordinary-stock shadow replays now expose `atr_exits` separately from the
existing next-bar benchmark. Wilder ATR(14) is seeded with the mean of the
first 14 true ranges in the supplied session; it uses no bars after the
signal. Each hypothetical long enters at the next five-minute open.
Barriers use the signal ATR and entry price and remain fixed for that trade.
The stop multiples (1, 1.5, 2) and target multiples (1.5, 2, 3) form nine
combinations, each compared to the 60-minute exit on the identical sample.

Stops gapping past the barrier fill at the worse open; targets gapping in
the favorable direction get no improvement. If both barriers are touched
within a bar after its open, the stop wins. Untriggered variants exit on
the twelfth bar's close. Incomplete windows, zero-volume execution windows,
and signals with an unusable ATR or a nonpositive stop in any variant are
excluded from all nine combinations. Net P&L includes the existing standard
fees, tax, and 0/5/10 bps per-side stress scenarios. Thresholds are continuous
prices, not tick-rounded or adjusted by the stress scenarios. Hypothetical
trades can overlap; these results are not portfolio returns. No order
placement, live alert, or factor/ranking change is introduced.

### ATR trailing stop research (exit phase 03)

`atr_trailing_exits` is a sibling of the unchanged fixed `atr_exits` report.
It uses the same nine stop/target pairs, signals, entry, ATR distance, target,
time cap, sample exclusions, and trade costs. The initial stop is the fixed
ATR stop. After an execution bar survives, the trailing stop is raised to
the bar's high minus the original stop distance if that is higher than the
current stop. The raised stop applies on the following bar only: a bar's own
high cannot retroactively stop its low. A gap below the active stop fills at
the worse open. An ambiguous dual touch still gives priority to the stop.
Each trailing result reports its initial and final active stop, and the
net P&L for the paired fixed ATR exit under the same slippage assumptions.
This is OHLC research only, without tick rounding or live orders.

### Taiwan price-grid and execution-cost comparison (exit phase 04)

On ordinary listed and OTC stock trades with a canonical `.TW` or `.TWO`
symbol, the historical next-bar, fixed-horizon, fixed ATR, and trailing ATR
models add `tick_costs_by_slippage_bps`. Legacy continuous-price fields and
signal/exit selection are unchanged. For each 0/5/10 bps per-side scenario,
move the modeled entry up and exit down by the specified stress, then round
buys up and sells down to the price grid. A price too low for an adverse sell
tick leaves that scenario unavailable instead of assuming a better fill.
Fees and tax are calculated on the rounded prices; gross, commission, tax,
and net TWD are separately visible. The existing paper model assumes a
0.1425% commission per side, a TWD 20 minimum, and half-up TWD rounding.
Actual commissions, discounts, and broker statement rounding can differ.

The six historical tiers at NT$10, 50, 100, 500, and 1,000 use steps of
0.01, 0.05, 0.10, 0.50, 1, and 5 TWD. From 2027-07-05 (Taiwan trade date),
both exchanges use a 1 TWD step at 1,000 and above. Sources:
[TWSE Article 62](https://twse-regulation.twse.com.tw/TW/law/DOC01.aspx?FLCODE=FL007304&FLNO=62),
[TPEx current trading rules](https://www.tpex.org.tw/zh-tw/mainboard/trading/rules/system.html),
[TPEx amendment notice](https://www.selaw.com.tw/Chinese/AdministrativeOrderResult?guid=90c35f23-c230-415d-87b2-f977eea6bc03).

The default sell-tax scenario remains 0.3%. From 2017-04-28 through
2027-12-31 a separate 0.15% what-if is shown only as conditional on cash
day-trade eligibility; the backtest cannot establish actual eligibility.
Dates before 2017-04-28 are outside this model's coverage.
[Tax statute, Articles 2 and 2-2](https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=G0340078).

ATR reports include the paired tick-adjusted 60-minute result; trailing
also links the matching fixed ATR result by scenario. These are research
stress prices, not observed or guaranteed fills. The replay does not model
market depth, payment settlement, or order execution. It also fills orders at
the daily price limits; `app/day_trader/limit_stress.py` measures that effect
afterwards, on past data only, without feeding back into the replay or the
registered forward validation. A buy at an open on limit-up is dropped; a sell
while locked at limit-down waits for the first later traded bar that opens
above the limit, also on following sessions. On 158 TWSE stocks from
2024-02-15 to 2026-04-01 (`scripts/report_limit_stress.py`, 9,218 matched
signals, 23 exits, 5 bps slippage per side) 104 signals were dropped and 22
single exits delayed, 17 of them overnight. Mean net results stay between
-2,558 and -2,495 TWD per 1,000-share trade; the change is -1 to +6 TWD, from
the dropped signals, and within 0.3 TWD on the trades that remain. The archive
has no closing auction, so its previous close can differ from the official
one; with every price within 1% of a limit treated as locked, 307 signals
drop, 168 exits are delayed (86 overnight) and the change is -7 to +8 TWD.
Not covered: signals whose next hour had a bar without trades (10,698), which
the replay already excludes and where a locked stock is most likely to end up.

### Why the breakout loses (2026-12-31, exploration)

`scripts/report_day_trade_losses.py` splits the replayed trades of 146 TWSE
stocks (2024-02-16 to 2026-04-01) into parts, in bps of the entry value, with
standard errors clustered by day. This describes seen data. It is not evidence
for any variant and changes nothing in the registered v2 forward validation.

| 60-minute exit | Signals | Gross | Slippage and ticks (5 bps a side) | Commission | Tax | Net |
| --- | --- | --- | --- | --- | --- | --- |
| As replayed | 9,204 | +2.4 (SE 2.0) | -43.5 | -29.0 | -30.0 | -99.9 |
| Without the volume filter | 15,947 | -4.7 (SE 1.5) | -42.8 | -29.1 | -29.9 | -106.5 |

The replay drops signals whose next hour has a bar without trades. That is only
known afterwards, and it flatters the result by about 7 bps. Without it the
signal has no gross advantage at any of the horizons from 15 minutes to 13:25.
Groups by time of day, volatility, turnover, relative volume, price, gain on the
day and market direction reach at most +18 bps gross (lowest turnover quarter,
held to 13:25), below the lowest realistic cost of about 23 bps (halved
day-trade tax, commission at 28% of the standard rate, no slippage at all).
No further tuning is planned. This covers these stocks, dates and exits; it does
not prove that no breakout rule can work. Signals whose entry bar had no trade
stay excluded in both rows, and an exit bar without a trade uses the last price.

### Matched after-cost performance (exit phase 05)

The ordinary-stock shadow replay adds `exit_performance`: the next-bar
benchmark, four fixed holding periods, nine fixed ATR pairs and nine
trailing ATR pairs (23 exits). All modes and all 0/5/10 bps scenarios use
the same subset of breakout signals with modeled tick-adjusted costs.
Candidate IDs are the union of trade rows from the 23 exits. A candidate
missing any exit row, or missing a modeled fill for any exit/slippage
pair, is excluded from the common cohort and counted separately. Earlier
trade/exclusion reports remain available; pending signals that produced
no trade rows are not candidates in this comparison.

Metrics use the ordinary stock sell-tax scenario and report wins, losses,
breakevens, net TWD, win rate (wins divided by all matched trades,
including breakevens), mean net P&L per trade, profit factor (sum of
positive P&L divided by the absolute sum of negative P&L), and maximum
realized drawdown in TWD. Ratio/mean outputs are decimal strings rounded
to six places; unavailable statistics are null, with an explicit reason
for profit factor. Exits are ordered by exit bar end and same-time P&L is
grouped before calculating drawdown from a zero starting cumulative P&L.
This drawdown does not measure intratrade peaks or portfolio risk; trades
can overlap and are not constrained by capital. These are in-sample
research statistics, not evidence of future performance.

### Walk-forward exit validation (phase 06)

Run offline with a pinned ordinary-stock archive and consecutive TWSE
reference months in the usual `SYMBOL.csv` and `SYMBOL-YYYY-MM.json` files:

```sh
python -m scripts.check_intraday_walk_forward ./data-dir 2330 2024-04 2024-05 2024-06
```

The script reuses the archive-checksum, daily OHLC and interval validation.
These checks do not authenticate each intraday trade or volume print. By
default, each fold uses the previous 20 accepted sessions to choose one
of 23 fixed exit variants by net TWD at 10 bps per side, before moving on
to the next five accepted sessions. The tested strategy is frozen for the
entire test fold. A tie prefers fixed 60 minutes, then lexical strategy ID;
fewer than five shared training trades abstains. Windows count accepted
sessions, not calendar days; rejected sessions are listed and incomplete
trailing folds are not scored. Test windows do not overlap, and all signal
and exit data are confined to their trading day.

The report pairs every selected exit with a fixed 60-minute exit on the
same tick-modeled, standard-tax test cohort at 0/5/10 bps. Fold and pooled
figures do not mix in training outcomes. Prior test sessions may enter
training in later folds only after their test window ends. See the report
for sample counts, actual dates, abstentions, and net difference versus the
baseline. Do not select new parameters from this report and claim the same
test windows are still untouched. This is descriptive research, with no
portfolio constraints, no live orders, and no assurance of profitability.

### Cross-system regression gate (phase 07)

The existing GitHub Actions pytest job now exercises
`tests/test_v3_shadow_regression.py`: authenticated shadow research through
the real worker, strict projection of its replay summary, unwritable research
state, and shared instrument identity across the existing FastAPI, Streamlit,
and LINE entry points. SQLite, synthetic identities, outbound network
denials, and stubbed LINE sends keep the regression isolated. Signed LINE
redelivery must not repeat a reply or alter a different user's watchlist.

The opted-in admin API returns a bounded replay summary (signal, timestamp,
sample count, and aggregate cost-adjusted metrics) instead of the raw
snapshot, source URL, or individual fills. It never grants execution. The
admin Streamlit form accepts an optional five-minute JSON snapshot and
shows the returned 23-strategy table by slippage assumption. Changing the
display scenario does not rerun the worker. The standalone walk-forward
CLI remains offline; no production schedule,
push notification, or broker integration is activated by this change.

To run only the cross-system regression:
`python -m pytest -q tests/test_v3_shadow_regression.py`.

### Release-candidate acceptance (phase 08)

From a clean checkout of the candidate commit, install the development
requirements and run:

```sh
python -m pytest -q tests/test_v3_release_acceptance.py tests/test_v3_shadow_regression.py tests/test_walk_forward.py
python -m pytest -q
```

The release test starts the same ASGI app/lifespan as the deployment in fresh
Uvicorn processes bound only to loopback. It uses temporary SQLite data and
synthetic users from an explicit environment with no production credentials.
The matrix verifies health/readiness/version, default-off and individual
opt-in flags, denial for unauthorized callers, the real shadow worker,
bounded performance results, and a restart with the feature off. Watchlist
data remains intact and paper account, order and execution counts never
change. The cross-system suite covers Streamlit and signed LINE behavior
without a real LINE send. The offline suite covers calendar, matched cohort,
and walk-forward train/test separation.

To test backend startup with production-only dependencies, build a separate
virtual environment with `requirements.txt` and provide the path to that
environment's Python via `V3_ACCEPTANCE_API_PYTHON` when running the gate from
the development environment.

Release checklist:

1. Require the candidate PR CI and the isolated release gate to pass.
2. Review changes to startup flags and data requirements. The new research
   UI remains opt-in; merging does not enable the API or UI flags. Do not
   change production flags as part of the acceptance run.
3. With separate authorization to merge and deploy, verify the deployed
   commit and read-only `/health`, `/ready`, and `/version`. Do not use an
   actual LINE send or broker order as a health check.
4. If the feature must be withdrawn after release, keep Shadow Mode off
   via approved feature configuration or revert the affected release; verify
   both readiness and retained state. The local off-restart test is not a
   test of a production rollback or a live market connection.

Passing this gate validates software integration, not profitability,
live order readiness, or real-world data availability.

### Cross-symbol out-of-sample validation (phase 09)

```sh
python -m scripts.check_cross_symbol_walk_forward ./data-dir 2024-05 2024-06 --symbols 2002 2303 2330
```

The offline runner requires at least two different pinned ordinary-stock
archives and the existing official daily reference JSON for **each** stock
and month. Windows use only dates accepted for every requested stock.
Rejected and valid-but-noncommon dates are listed separately. Missing or
non-JSON reference files fail the run rather than permitting unverified
inputs or screening out an entire stock silently.

For each non-overlapping five-session test window, hold out each stock
entirely and choose among the same 23 exit variants using the previous
20 common sessions of the **other** stocks only. Training uses the
standard-tax, 10 bps per-side tick-cost scenario. The ranking averages net
bps per trade over tick-rounded entry notional within each peer and weights
peers equally, so a high-priced stock or a stock with more signals does
not dominate. At least five matched trades are required from every peer;
otherwise that holdout/fold abstains. Ties prefer the fixed 60-minute
baseline, then lexical strategy ID. The held-out stock's previous and
current outcomes never select its strategy.

Report selected and fixed 60-minute outcomes on the same held-out
signals for 0/5/10 bps per side, with per-stock pooled test results. No
aggregate across distinct stocks is presented as a portfolio return.
Report the sample counts, exclusions and abstentions alongside results;
common-date selection and a small number of trades limit generalization.
Neither this test nor passing CI establishes profitability. The runner
does not use an API, activate research flags, or connect to a broker.

### Replay input preparation and coverage check (phase 10)

Save the TWSE monthly daily-price report locally as its original JSON or HTML,
or copy its title, headers and daily rows to a UTF-8 tab- or pipe-separated
text file (omit the footnotes). Use the public STOCK_DAY URL for that stock
and month. No network call is made by the importer. For an example source,
see the [TWSE May 2024 report for 2330](https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=20240530&response=html&stockNo=2330).

```sh
python -m scripts.prepare_twse_replay_inputs import ./twse-2330-may.txt ./data-dir \
  --format table --symbol 2330 --month 2024-05 \
  --source-url 'https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=20240530&response=html&stockNo=2330'
python -m scripts.prepare_twse_replay_inputs preflight ./data-dir \
  --symbols 2002 2303 2330 --months 2024-05 2024-06 --require-provenance
```

The importer checks the report title, date and requested stock, then rejects
duplicate days, values outside the month's scope, malformed prices and access
error pages. It creates the usual SYMBOL-YYYY-MM.json plus a provenance
sidecar recording the supplied source URL, format, and SHA-256 of both input
and normalized bytes. It never overwrites different existing files. Preserve
the original export alongside, especially when the source is a copied table.
A matching checksum proves file identity, not source authenticity or that a
manually copied table contains every exchange session.

Preflight lists missing archive/reference files, archive hash mismatches,
unusable references, provenance issues and common usable dates across the
requested stocks. Where an archive is valid and its reference is present,
it runs the existing daily OHLC and interval check; it does not invent any
missing dates. The gate exits 2 when blocked. Default minimum common sessions
is 25 (the default 20-session training window plus one five-session test
window); it does not require a profitable result or enough training signals.
Without --require-provenance, legacy valid references remain usable with a
warning; malformed or mismatched sidecars always block. This preparation
tool changes no production settings and makes no exchange requests.

### Guarded cross-stock evidence report (phase 11)

```sh
python -m scripts.report_cross_symbol_evidence ./data-dir \
  --symbols 2002 2303 2330 --months 2024-05 2024-06 > evidence-report.json
```

This optional offline entry point copies only the requested archive,
reference and provenance files into a private temporary snapshot before
preflight and evaluation. The output records SHA-256 for those exact
bytes, all window and coverage parameters, and a deterministic evidence ID.
Record the running Git commit separately. The ID proves reproducibility
of these inputs and settings, not source authenticity. Symlinks and files
over 32 MiB fail input validation. No source file is overwritten and no
reference URL is fetched.

The JSON status and process exit code distinguish four outcomes:

| Status | Exit | Contents |
| --- | --- | --- |
| input_blocked | 2 | Input blockers and official report request links for repair. No walk-forward evaluation or performance. |
| insufficient_oos_coverage | 3 | Validated inputs and test coverage counts, but no performance or selected-strategy output. |
| evaluation_blocked | 4 | The replay failed or its common dates/cohort were inconsistent with preflight. No performance. |
| descriptive_report_ready | 0 | Full per-stock held-out comparisons under the configured evidence thresholds. |

The default reporting thresholds are three evaluated folds and 20 matched
out-of-sample trades **per held-out stock**. Each of its training peers
must still meet the existing minimum-trades rule. These are pragmatic
reporting gates, not statistical confidence thresholds, profitability
requirements, deployment approval or permission to trade. Choose and record
thresholds before looking at results. The existing low-level walk-forward
command remains available for exploratory research and is unchanged.

### Import TWSE CSV downloads and backfill a batch (phase 12)

Open [TWSE Individual Stock Daily Transactions](https://www.twse.com.tw/zh/trading/historical/stock-day.html)
and export the requested stock/month as CSV. For the 2024 pilot, copy
[the four-report manifest](examples/twse-pilot-batch.json) into a folder,
save the 2002 / 2303 May and June reports next to it using the filenames
in the manifest, and run:

```sh
python -m scripts.prepare_twse_replay_inputs import-batch ./downloads/twse-pilot-batch.json ./data-dir
python -m scripts.report_cross_symbol_evidence ./data-dir \
  --symbols 2002 2303 2330 --months 2024-05 2024-06 > evidence-report.json
```

Import the original CSV rather than opening and resaving it in a
spreadsheet. The importer supports UTF-8 (including BOM) and CP950.
It verifies the title, dates, prices and declared TWSE source URL,
then records the exact original file hash. The batch accepts CSV,
JSON, HTML and copied tables. It checks every input and existing-output
conflict before writing, refuses to overwrite differing outputs, and
can be rerun with the same original bytes. Imports do not fetch the
declared URL or prove the original file's authenticity. Successful
import is not a successful replay: the existing evidence report
still verifies the pinned archives, common dates and test coverage.

### Verify original TWSE reports before replay (phase 13)

```sh
python -m scripts.report_cross_symbol_evidence ./data-dir \
  --symbols 2002 2303 2330 --months 2024-05 2024-06 \
  --raw-manifest ./downloads/all-originals.json > evidence-report.json
```

Use the phase 12 batch manifest format. For strict verification, list
exactly one original report per requested stock and month: the three
stocks and two months above need six entries, including both 2330
originals in addition to the four in the phase 12 backfill example.
Keep the original files next to the manifest. The tool reads but does
not change or download them. CSV, JSON, HTML and copied tables are
supported; declare the format and original source URL recorded at import.

The report hashes each bounded original and reproduces the normalized
reference from the same bytes. It compares the hash, normalized file and
provenance against the frozen snapshot used for replay. Missing, changed
or mismatched originals stop evaluation with `input_blocked` (2) and
appear in `raw_reference_audit`. The strict evidence ID also binds the
manifest and per-report hashes. This proves local consistency, not that
the exchange published a given file. Existing commands without
`--raw-manifest` still check the normalized snapshots and recorded
provenance only, and retain the previous evidence ID format.

### Detect partial monthly reports (phase 14)

A matching original and monthly reference can both omit rows, so
provenance alone is not a completeness check. Preflight reconciles
the month with each stock's own pinned intraday archive, using Taipei
dates and timestamps on the existing regular five-minute replay grid.
If the archive has an on-grid bar for a date not in the monthly
reference, `intraday_dates_missing_from_reference` lists the dates and
blocks evaluation even when the remaining dates meet the overlap gate.
The evidence report lists the affected stock/month for re-download.
This applies with or without `--raw-manifest`.

The reverse case is recorded as `reference_without_intraday` and
remains an excluded session, subject to the existing overlap and
sample gates. Dates absent from both inputs cannot be detected by this
comparison. It is not an official trading-calendar or full-feed audit,
does not infer missing prices, and adds no data download.

### Turn a blocked evidence run into a CSV backfill checklist (phase 15)

```sh
python -m scripts.plan_twse_backfill ./evidence-report.json ./downloads
```

Use the output from the guarded evidence command, including when it exits
with code 2. The checklist regenerates public TWSE CSV request links from
the requested stock/month pairs. It ignores links and filenames embedded
in the evidence report. Download original CSVs using the official
individual-stock query page if a direct link does not open. Save each as
the exact `expected_csv` name, and rerun the command. It labels files
missing, invalid, or structurally validated without writing, downloading,
adding prices, or claiming authenticity.

After every requested CSV passes, generate a **new** batch file next to
those downloads and use the existing importer:

```sh
python -m scripts.plan_twse_backfill ./evidence-report.json ./downloads \
  --manifest-only > ./downloads/backfill-new.json &&
  python -m scripts.prepare_twse_replay_inputs import-batch \
    ./downloads/backfill-new.json ./data-dir
```

A blocked plan exits with code 2 and writes no manifest to stdout in
`--manifest-only` mode. Use a new filename so shell redirection does
not truncate an existing manifest. The manifest covers the requested
repairs only. Import into a staging directory if files would conflict;
the importer will not overwrite them. A successful import still needs
a fresh guarded evidence run. For strict raw verification, combine the
repair and existing originals into one manifest covering the full replay.

### Stage original CSVs without renaming them (phase 16)

```sh
mkdir -p ./staging
python -m scripts.stage_twse_backfill ./evidence-report.json ./staging \
  --csv './downloads/download.csv' './downloads/download (1).csv' \
        './downloads/download (2).csv' './downloads/download (3).csv'
```

Pass the exact original CSVs as individual paths, in any order. The
report title identifies the stock and month; the source filename does
not. Each requested slot must match exactly one valid original, and
unexpected, missing, duplicate or malformed inputs stop the whole batch
before any output is created. Input files are unchanged and never read
from a folder scan. The staged originals use canonical filenames and
retain the exact input bytes.

Every successful run creates a new isolated folder with `originals/`
and `references/`. The first contains the copied CSVs and batch
manifest; the second contains the normalized references and their
provenance. The workflow does not overwrite prior runs or change the
active replay data. The stage covers only the repair and does not
authenticate the source or run a backtest. Review the results and use
a fresh guarded evidence run with the full archive and reference set.

### Test a staged backfill without changing active data (phase 17)

```sh
python -m scripts.verify_staged_twse_backfill ./blocked-evidence.json \
  ./data-dir ./staging/twse-backfill-EXAMPLE \
  --existing-originals ./retained-originals/batch.json > repaired-evidence.json
```

Use the same blocked evidence report that produced the staged bundle.
The active data must still match that report's input fingerprints.
The existing-originals manifest must cover exactly the stock/months
not being repaired; omit it only when the bundle covers the full
original scope. Keep each original beside its manifest.

The command freezes active inputs, reimports staged originals into the
private copy, compares them with the staged reference files, combines
the original manifests, and runs strict evidence verification with the
original window and coverage settings. It neither promotes files nor
changes the original data or bundle. The output links both evidence
runs and uses the standard evidence exit codes. Stale inputs, a failed
raw audit, missing dates, or insufficient sample coverage are never
silently promoted to a successful research result.

### Read or share a compact evidence summary (phase 18)

```sh
python -m scripts.summarize_cross_symbol_evidence ./repaired-evidence.json > ./evidence-summary.md
```

Use the JSON emitted by either the guarded evidence report or staged
backfill verification. This offline command creates a Traditional
Chinese Markdown summary from the saved report, not another replay.
It distinguishes input blockers, evaluation failure, insufficient
out-of-sample coverage, and readiness for a descriptive report. It
lists affected stock/month requests and safely uses the official query
page rather than copying arbitrary links or paths from the input.
Returns, profit figures and strategy rankings are never copied into the
summary. A valid report renders with exit code 0 even when the research
status is blocked; use the original JSON or original command for
machine-readable research decisions. No files or data are modified by
the formatter itself.


### P0 participation stress for Taiwan replay

The guarded evidence command accepts `--max-participation-bps 100` for a
1% per-bar participation stress assumption. For the existing 1,000-share size
this requires at least 100,000 reported shares in **each** completed bar of
the next 60-minute window. All exits, baseline, peer training and held-out
tests use the same surviving signals. The output reports per-stock excluded
matched signals, and freezes the cap in the evidence recipe. Omitting it keeps
prior behavior and fingerprints. Staged backfill verification preserves the cap.

This is a descriptive liquidity stress screen, not an executable trade rule:
it uses post-signal volume from the entire fixed window, including bars after
early exits, solely to keep the comparison on the same cohort. The historical
archive volume is used as reported; daily TWSE OHLC and coverage checks do not
certify each intraday volume print or its units. No order-book depth, queue
priority, price-limit fill, or partial fills are inferred. The guarded report
still suppresses performance when sample coverage fails.

### Read-only P0 acceptance: 2024 May–June

On 2026-12-04, the six original TWSE STOCK_DAY CSV files for 2002, 2303,
2330 and both months were downloaded and verified against their normalized
copies. Their live CSV footers include unnumbered descriptive notes; the importer
now accepts only the known forms after the footer begins, and still refuses
unexpected content or appended data rows.

| Held-out stock | Baseline: valid folds / matched trades | 1% volume screen: valid folds / matched trades |
| --- | ---: | ---: |
| 2002 | 3 / 5 | 1 / 3 |
| 2303 | 1 / 2 | 0 / 0 |
| 2330 | 2 / 4 | 0 / 0 |

The same 41 common sessions passed input verification in both runs. The standard
3-fold, 20-trade gate was not met, so no performance or selected exit is published.
The evidence IDs begin `44c31eed873a` (baseline) and `9ec2cf22280b2` (1% volume
screen). Do not lower the gate to publish this sample; a separately predefined
longer coverage window is needed.

### Longer pre-registered window: 2024-07 to 2026-03 (2026-12-18)

The window was fixed in `.github/workflows/day-trader-evidence.yml` before
the run: every complete month after the 2024 May–June evaluation up to the
pinned archive's last complete month (2026-03). No month was removed by
hand; sessions that fail the daily OHLC or interval checks are rejected by
the existing preflight. Signal, exits, costs and the 3-fold / 20-trade gate
are unchanged. The workflow downloads the pinned archives and the 63 TWSE
STOCK_DAY JSON reports on a GitHub runner (the batch limit was raised from 24
to 96 reports for this), then runs import-batch, the strict `--raw-manifest`
evidence report and the summary.

Run 50211643878 (evidence ID begins `8e97706bcd1e`): 367 common sessions
passed verification.

| Held-out stock | Valid folds / matched trades |
| --- | ---: |
| 2002 | 3 / 5 |
| 2303 | 8 / 13 |
| 2330 | 7 / 16 |

Status `insufficient_oos_coverage`: no performance or selected exit is
published. Nine times more sessions still gave fewer than 20 held-out trades
per stock, because the 20-bar breakout fires rarely and most folds abstain
when a peer has fewer than five training trades. Lengthening the window
alone will not reach the gate; a different, separately pre-registered design
(for example more pinned stocks) would be needed. Do not lower the gate.

### Second pre-registered window: whole archive 2024-02 to 2026-03 (2026-12-18)

Fixed in the workflow (`window: maximal`, commit cfb0a59) before its run, as
the last run of this design: same three stocks, signal, exits, costs and the
3-fold / 20-trade gate. It contains the first window and the 2024 May-June
months already evaluated, so it is a maximal-coverage check, not new
independent evidence. Both windows' results are kept.

Run 50252217429: 450 common sessions passed verification.

| Held-out stock | Valid folds / matched trades | Matched signals incl. abstained folds (descriptive only) |
| --- | ---: | ---: |
| 2002 | 8 / 13 | 80 |
| 2303 | 10 / 16 | 113 |
| 2330 | 11 / 19 | 106 |

Status `insufficient_oos_coverage` (INSUFFICIENT_EVIDENCE): no performance or
selected exit is published. Most test signals fall in folds that abstain
because a peer stock had fewer than five training trades, so the binding
limit is peer training depth, not signal frequency. The ceiling column is a
diagnostic and never counts toward the gate. The only legitimate ways
forward are more independent real data (for example more pinned stocks
chosen without looking at signal counts) or a separately pre-registered v2
design reported on its own. Lowering any threshold, or choosing stocks by
signal count, is not allowed.


### v2 pre-registration: pooled peer training (registered 2026-12-21, before any v2 run)

Chosen by BOSS after v1 stayed `insufficient_oos_coverage`. This section is
committed before the code that runs it and before any v2 result exists.

| Item | v2 (`v2_pooled`) |
| --- | --- |
| `peer_rule` | `pooled` (v1 = `each`, unchanged default) |
| Stocks | 2002, 2303, 2330 |
| Months | 2024-02 to 2026-03 (26 months, same as v1 maximal); custom months refused |
| Train / test | 20 / 5 common sessions |
| `min_train_trades` | 5 |
| Abstain rule | peers' baseline training trades **summed** < 5 × number of peers (10 for 2 peers); a peer with 0 trades no longer forces abstention by itself |
| Ranking | `pooled_mean_net_bps`: every peer training trade weighted equally (v1 averages within each stock, then across stocks) |
| Signal, exit candidates, costs, slippage, fills | unchanged from v1 |
| Gate | unchanged: every stock needs 3 valid folds **and** 20 matched trades; no pooling across stocks |
| `tradable` | False |

Disclosed per fold (diagnostics only, never part of the gate): total peer
training trades, active peers and the largest single peer's share.

Expected regression property: with the same inputs, every fold v1 evaluated
is also evaluated by v2, so matched trades cannot fall below v1 maximal's
13 / 16 / 19. A drop means a data or implementation error.

Reading rules, fixed now:

- `input_blocked` / `evaluation_blocked`: no research conclusion.
- `insufficient_oos_coverage`: v2 also lacks evidence; this research line stops.
- `descriptive_report_ready`: descriptive performance may be shown. Main
  metric: each stock's `net_delta_twd_by_slippage_bps` at the existing
  ranking slippage (selected exit minus baseline). All three > 0: consistent
  descriptive improvement worth an independent test; mixed: no cross-stock
  evidence; all ≤ 0: no improvement observed. Absolute net P&L and the other
  slippage cases are always shown; no case is picked afterwards.
- Not allowed after seeing v2: another month window, a 5-trade pooled
  threshold, another ranking, or choosing the better of v1 and v2 as
  confirmation. A technical failure may be re-run with the same spec.

Disclosure: the pooled threshold and trade-weighted ranking were proposed
after seeing v1's peer shortages and abstentions. The months are the same as
v1 maximal, so the data already informed the rule design. Folds still train
before they test, but the result is exploratory and descriptive only: not an
independent out-of-sample confirmation, not proof the strategy works, and not
a basis for live trading.

### v2 result (2026-12-21)

Run 50707155704 (commit 867feb9, evidence ID begins `1a4aff4419e8`): 450
common sessions, status `descriptive_report_ready`. GitHub artifacts cannot be
downloaded from the development sandbox, so the same spec was run again only to
print the registered reading in the job log (runs 50708066880 and 50708959423,
same evidence ID, same coverage).

| Held-out stock | Valid folds / matched trades | Folds with one active peer |
| --- | ---: | ---: |
| 2002 | 19 / 39 | 0 |
| 2303 | 24 / 43 | 0 |
| 2330 | 25 / 49 | 2 |

Net TWD, selected exit vs baseline (1,000 shares, modeled TW costs):

| Stock | Slippage bps per side | Selected | Baseline | Delta |
| --- | ---: | ---: | ---: | ---: |
| 2002 | 0 / 5 / **10** | -4,872 / -8,462 / **-8,512** | -4,522 / -8,410 / **-8,410** | -350 / -52 / **-102** |
| 2303 | 0 / 5 / **10** | -13,329 / -19,874 / **-20,023** | -13,730 / -20,522 / **-20,522** | +401 / +648 / **+499** |
| 2330 | 0 / 5 / **10** | -315,098 / -532,842 / **-536,826** | -266,315 / -507,954 / **-507,954** | -48,783 / -24,888 / **-28,872** |

Registered reading: **mixed** (only 2303 improves at the primary 10 bps), so
there is no cross-stock evidence that choosing exits on peers improves on
the baseline. Every stock and slippage case loses money in absolute terms for
both the selected exit and the baseline. The 20-bar breakout entry, as
modeled, did not make money on these three stocks over 2024-02 to 2026-03.
Per the stopping rules this research line ends here; this result is
exploratory and is not a basis for live trading.

### v2 forward validation (registered 2026-12-23, before any forward data exists)

Chosen by BOSS on 2026-12-23 after the v2 result above: validate the **unchanged** v2 rule on
data that did not exist when it was designed. This is an independent replication attempt, not
an extension of the v1/v2 sample. Design reviewed with Codex before registration
(reviews/2026-12-23-daytrader-oos-pre.log in the project files).

Why forward: the pinned 5-minute archive (voidful/tw_stocker) stops at 2026-04-01, Yahoo keeps
only about 60 days of 5-minute bars (about 4 v2 trades per stock), and our own SPARK minute bars
start in December 2026. No untouched past data can meet the gate.

| Item | Fixed now |
| --- | --- |
| Rule | v2 exactly as registered above (`peer_rule=pooled`, ranking `pooled_mean_net_bps`, signal, exit candidates, costs, fills unchanged) |
| Rule reference commit | `ca4f69d38506fea5b26b22c3f4f14320a3ce9fac` (main on 2026-12-23) |
| Stocks | 2002, 2303, 2330 |
| Registered cohort | sessions from 2027-01-01 through 2028-06-30 |
| Train / test | 20 / 5 common sessions, both inside the cohort |
| Abstain | peers' summed baseline training trades < 5 x peers (10 for 2 peers), as v2 |
| Gate | every stock: 3 valid folds **and** 20 matched trades; no pooling across stocks |
| Evaluation | once, from a data checkout that already holds a run started on or after 2028-07-12 00:00 Taipei; only runs started before the cutoff 2028-07-11 00:00 Taipei count |
| `tradable` | False |

Data and verification:

- Source: Yahoo Finance 5-minute OHLCV (`yfinance`, `auto_adjust=False`, no pre/post market) for
  `<code>.TW`, collected by `.github/workflows/day-trader-forward.yml` (`scripts/collect_forward_bars.py`).
  One source for the whole cohort; no switching.
- Stored append-only on the branch `data/day-trader-forward`: every download as received, one
  normalized file per completed session (Taipei timestamps), every distinct TWSE `STOCK_DAY`
  report, and one new manifest file per run (`manifests/*.jsonl`) with SHA-256, retrieval time
  and collector commit. The push only ever adds files. A stored
  session is never rewritten; a differing later download is logged as a conflict and the first
  copy is used. The job fails rather than change or delete a stored file.
- A session is stored only when complete: every 5-minute bar from 09:00 to 13:20 (13:25
  optional), no duplicates, finite prices. Incomplete downloads are kept as originals and logged
  as `incomplete`; a later complete download can still become the first copy.
- Sessions are verified against the TWSE `STOCK_DAY` reports with the existing preflight rules
  (first bar's open equals the official open, all bars inside the official low/high, positive
  volume after the opening bar),
  using for each month the last report retrieved after that month ended (the collector fetches
  the previous month again during the first 10 days of each month). Rejected sessions are counted
  and published, never hand-picked.
- No application database access, secrets, orders or LINE messages.
- Collection before 2027-01-01 only tests the pipeline and is not part of the cohort.
- The input adapter that feeds these files to the unchanged evaluator (the current pipeline
  only accepts the pinned archive hashes) must be committed, tested on the historical fixtures
  and its commit recorded here **before 2027-01-01**. If that slips, the cohort start moves to the
  first month that begins after the adapter commit, and the end moves by the same amount. The
  same commit freezes the dependency versions and the conflict and verification selection rules.

Input adapter (added 2026-12-23, before the cohort):

- `scripts/forward_evidence_inputs.py` rebuilds, from the data branch, exactly the inputs the
  existing pipeline reads: one `<code>.csv` per stock (cohort sessions only, concatenated in date
  order, same columns and bar start times as the pinned archive) and, per stock and month, the
  governing TWSE report with a `batch.json` for the existing `import-batch`.
- Selection is mechanical: a session counts only if its file matches the first `bars` manifest
  entry for that stock and date, re-checked for its own date, Taipei time, the exact 09:00..13:20
  grid (13:25 optional), finite values and the manifest row count; an unlisted, changed or
  malformed file, a second `bars` entry, a manifest not named after its single timezone-aware
  retrieval time, or two runs at the same time stops the build. The governing report is the last
  retrieval made on or after the first day of the next month (Taipei); a tie stops the build; a
  month without one is left out, so the existing preflight blocks it.
- Cutoff: only manifest entries from collection runs that started (the run's retrieval time)
  before 00:00 Taipei on day 11 of the month after the last cohort month count (2028-07-11 for
  this cohort; the collector re-fetches the previous month on days 1-10). The registered run also
  needs the data checkout to hold a run that started at least one day after the cutoff, so every
  counted run (15-minute job limit) has already been pushed; the collection workflow must keep
  running until then. Because the branch is append-only, every evaluation after that gives the same
  inputs; the runner prints the data branch commit it read. The integrity checks cover the whole
  branch, later runs included: a damaged branch gives no evidence.
- `scripts/report_forward_evidence.py` runs build, import, and the unchanged
  `report_cross_symbol_evidence` with `--peer-rule pooled`, the three stocks, the 18 cohort months
  and the v2 defaults. It accepts the rebuilt archive hashes through
  `check_intraday_slippage.forward_archive_hashes` (same three stocks only, pinned hashes restored
  afterwards). It refuses to evaluate the cohort before the cutoff; `--pipeline-check` works only
  on months before 2027-01.
- Equivalence is tested (`tests/test_forward_evidence_inputs.py`): sessions written by the
  collector and rebuilt by the adapter give the same `out_of_sample` result as the same bars fed
  through the historical archive path (byte-identical archive, 13:25 bars included), and each
  blocking rule above has a test.
- Collector dependencies are pinned exactly in `requirements-forward.txt` (Python 3.13,
  installed with `--no-deps`, then `pip check`). A version may change only to restore a broken collection, with the
  same tests passing, and the change is recorded here.
- Adapter frozen on 2026-12-23 at branch commit `eb8b415e52275139acdafaa6dccf20c43b86589d` (Codex review rounds 1-4,
  last LGTM; reviews/2026-12-23-daytrader-adapter-r*.log in the project files). A squash merge
  changes the commit id, so the frozen files are also pinned by content, and
  `tests/test_forward_registration.py` fails if any of them changes:

  | Frozen file | SHA-256 |
  | --- | --- |
  | `scripts/collect_forward_bars.py` | `17f21b9c9d0e3959f34dab49c452236092bd952779fe65d0605c5d2dc9e02ae6` |
  | `scripts/forward_evidence_inputs.py` | `524054351813814709751da00df4db2ee79f2b83f218c67f5120fa09120227d5` |
  | `scripts/report_forward_evidence.py` | `e6a747b30997a9604258065256dfbef864c5914d2362473deb2be8fc19960de8` |
  | `requirements-forward.txt` | `13bc2359df72779a3214b22c6f140820ccd3d13db59c59e5b5c6e616a9b6804f` |

Reading rules (same as v2): `input_blocked` / `evaluation_blocked` = no conclusion;
`insufficient_oos_coverage` = stop, no extension; `descriptive_report_ready` = compare each stock's
selected-exit minus baseline net TWD at 10 bps per side: all three > 0 consistent descriptive
improvement, mixed no cross-stock evidence, all <= 0 no improvement. Absolute net P&L and the
0/5/10 bps cases are always shown. An improvement alone does not show profitability and is not a
basis for live trading.

Not allowed: looking at interim performance, adding earlier data to the cohort, changing the
source, removing sessions by hand, changing the window, stocks, thresholds, ranking or slippage
case, retuning anything, or picking between v1 and v2 afterwards. A technical failure may be
re-run with the same spec.
