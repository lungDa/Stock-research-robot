"""Time Machine: replay the rest of a Taiwan session 10,000 times before risking money.

Idea adapted from Jakeschincariol/day-trader-skill (MIT) trader-timemachine.
Model (revised after Codex review):
- Only sessions strictly before the trade date are used (no look-ahead).
- Each bar is sampled as one joint (open, high, low, close) tuple relative to
  the previous bar's close of the SAME historical session, so no impossible bars.
- Bars are drawn in blocks of consecutive slots from one historical session
  (block bootstrap), keeping short-run trend and volatility clustering; block=1
  gives the independent same-slot baseline.
- A gap through a level fills at the bar's open; when one bar touches both the
  stop and the target, the stop is assumed first (conservative).
- After an exit the path still runs to the close, so the close distribution is
  separate from the exit distribution.
- R is net of Taiwan commission and tax: realised net P&L / net loss at the stop.
A simulation describes the recent past, not a forecast: earnings, halts and
news can do things the sample never did.
"""
import random
from bisect import bisect_left
from datetime import date, time
from decimal import Decimal
from statistics import median

from app.day_trader.entry_timer import FIRST_END, LAST_END, TimedBar, check
from app.services.freshness import TAIPEI
from app.trading.sizing import round_trip_loss

MODEL_VERSION = "mc-block-v1"
SLOTS = 54  # 5-minute bars ending 09:05 ... 13:30


def slot_of(end):
    local = end.astimezone(TAIPEI)
    minutes = (local.hour * 60 + local.minute) - (FIRST_END.hour * 60 + FIRST_END.minute)
    if minutes % 5 or not 0 <= minutes // 5 < SLOTS:
        raise ValueError("bar end outside the 09:05-13:30 grid")
    return minutes // 5


def session_ratios(bars, day=None):
    """[(o, h, l, c) / previous close] for slots 1..53 of one complete, validated session."""
    from app.day_trader.entry_timer import _validate
    if len(bars) != SLOTS:
        raise ValueError("a complete session has 54 five-minute bars")
    checked = _validate(bars, bars[-1].end.astimezone(TAIPEI))
    if len(checked) != SLOTS or (day is not None and checked[0].end.astimezone(TAIPEI).date() != day):
        raise ValueError("session bars do not match their date")
    out = [None]
    for prev, bar in zip(bars, bars[1:]):
        p = prev.close
        if p <= 0:
            raise ValueError("non-positive close")
        out.append((bar.open / p, bar.high / p, bar.low / p, bar.close / p))
    return out


def _percentile(values, p):
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1))))
    return ordered[k]


def simulate(history, *, trade_date, entry_end, entry, stop, target, shares, asset_type="STOCK",
             order_mode="DAY_TRADE", fees=("STANDARD", "1", "20"), simulations=10_000, seed=42, block=3,
             flat_by=LAST_END):
    """history: {date: [TimedBar x54]} of complete past sessions. entry_end: bar end of the entry."""
    if not isinstance(trade_date, date):
        raise ValueError("trade_date required")
    if not 1 <= block <= 12 or not 100 <= simulations <= 100_000:
        raise ValueError("block 1-12, simulations 100-100000")
    entry, stop, target = float(entry), float(stop), float(target)
    if not stop < entry < target:
        raise ValueError("expected stop < entry < target")
    past = {}
    for d, bars in sorted(history.items()):
        if d >= trade_date:
            continue
        try:
            past[d] = session_ratios(bars, d)
        except ValueError:
            continue  # incomplete, misaligned or mislabelled sessions are left out
    if len(past) < 20:
        return {"status": "insufficient_history", "n_history_days": len(past),
                "reason": "至少需要 20 個完整的歷史交易日"}
    if entry_end.utcoffset() is None or entry_end.second or entry_end.microsecond:
        raise ValueError("entry_end must be timezone-aware and on a bar end")
    local_entry = entry_end.astimezone(TAIPEI)
    if local_entry.date() != trade_date:
        raise ValueError("entry_end must be on the trade date (Taipei)")
    start = slot_of(local_entry) + 1
    last = slot_of(local_entry.replace(hour=flat_by.hour, minute=flat_by.minute))
    if start > last:
        return {"status": "too_late", "reason": "進場後已無剩餘K棒"}
    fee_args = dict(asset_type=asset_type, order_mode=order_mode, trade_date=trade_date, fees=fees)
    risk = float(round_trip_loss(Decimal(str(entry)), Decimal(str(stop)), shares, **fee_args))
    days = list(past.values())
    rng = random.Random(seed)
    outcomes = {"target": 0, "stop": 0, "neither": 0}
    rs, closes, gaps, both = [], [], 0, 0
    for _ in range(simulations):
        price, exit_price, how, slot = entry, None, None, start
        while slot <= last:
            source = days[rng.randrange(len(days))]
            for s in range(slot, min(slot + block, last + 1)):
                o, h, l, c = (price * x for x in source[s])
                if exit_price is None:
                    if o <= stop:
                        exit_price, how = o, "stop"; gaps += 1
                    elif o >= target:
                        exit_price, how = o, "target"; gaps += 1
                    elif l <= stop:
                        exit_price, how = stop, "stop"
                        both += h >= target
                    elif h >= target:
                        exit_price, how = target, "target"
                price = c
            slot += block
        if exit_price is None:
            exit_price, how = price, "neither"
        outcomes[how] += 1
        closes.append(price)
        pnl = -float(round_trip_loss(Decimal(str(entry)), Decimal(str(round(exit_price, 2))), shares, **fee_args))
        rs.append(pnl / risk)
    n = simulations
    return {
        "status": "ok", "model_version": MODEL_VERSION, "seed": seed, "block": block,
        "n_history_days": len(past), "n_valid_paths": n,
        "p_target_first": outcomes["target"] / n, "p_stop_first": outcomes["stop"] / n,
        "p_neither": outcomes["neither"] / n,
        "mean_net_r": sum(rs) / n, "median_net_r": median(rs), "net_r_p05": _percentile(rs, 5),
        "price_at_flat_percentiles": {str(p): round(_percentile(closes, p), 2) for p in (5, 25, 50, 75, 95)},
        "flat_by": flat_by.strftime("%H:%M"),
        "gap_fills": gaps, "both_touched_count": both,
        "standard_error_pp": round((0.25 / n) ** 0.5 * 100, 2),
        "note": "以近期歷史重抽的模擬，不是預測；財報、停牌、消息面可能超出樣本",
    }


def history_orb(history, *, trade_date, target_r=1.0, shares=1000, asset_type="STOCK",
                order_mode="DAY_TRADE", fees=("STANDARD", "1", "20")):
    """Re-run the ORB rule on every past session: entry at the trigger close,
    stop at the opening-range midpoint, target at target_r times the risk, flat at 13:30."""
    fired = hit = stopped = neither = 0
    rs = []
    for day, bars in sorted(history.items()):
        if day >= trade_date or len(bars) != SLOTS:
            continue
        try:
            session_ratios(bars, day)
        except ValueError:
            continue
        signal = check(bars, symbol="history", setup="orb", now=bars[-1].end)
        if signal["state"] != "triggered":
            continue
        fired += 1
        rng_high = float(signal["level"])
        rng_low = min(b.low for b in bars[:3])
        entry = signal["trigger_close"]
        stop = (rng_high + rng_low) / 2
        target = entry + target_r * (entry - stop)
        i = bisect_left([b.end for b in bars], datetime_from(signal["trigger_end"])) + 1
        how, exit_price = "neither", bars[-1].close
        for bar in bars[i:]:
            if bar.open <= stop:
                how, exit_price = "stop", bar.open; break
            if bar.open >= target:
                how, exit_price = "target", bar.open; break
            if bar.low <= stop:
                how, exit_price = "stop", stop; break
            if bar.high >= target:
                how, exit_price = "target", target; break
        hit += how == "target"; stopped += how == "stop"; neither += how == "neither"
        args = dict(asset_type=asset_type, order_mode=order_mode, trade_date=day, fees=fees)
        risk = float(round_trip_loss(Decimal(str(entry)), Decimal(str(round(stop, 2))), shares, **args))
        if risk > 0:
            rs.append(-float(round_trip_loss(Decimal(str(entry)), Decimal(str(round(exit_price, 2))), shares, **args)) / risk)
    return {"sessions": sum(1 for d in history if d < trade_date), "fired": fired, "target_first": hit,
            "stop_first": stopped, "neither": neither, "mean_net_r": (sum(rs) / len(rs)) if rs else None}


def datetime_from(text):
    from datetime import datetime
    return datetime.fromisoformat(text)


def verdict(result):
    """One plain line for LINE or the UI."""
    if result.get("status") != "ok":
        return result.get("reason", "資料不足")
    t, s = result["p_target_first"], result["p_stop_first"]
    return (f"停利先到 {t:.1%}｜停損先到 {s:.1%}｜未觸及 {result['p_neither']:.1%}｜"
            f"平均淨 R {result['mean_net_r']:+.2f}｜樣本 {result['n_history_days']} 日")
