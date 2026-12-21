"""Owner-only LINE text for the live performance report (pure formatting, no I/O).

Concentration is shown only; there is no single-stock or sector cap (owner, 2026-12-19).
"""
from decimal import Decimal


def _twd(text):
    if text is None:
        return "—"
    value = Decimal(text)
    return f"{value:,.0f}"


def _pct(value):
    return "—" if value is None else f"{value * 100:.0f}%"


def _bps(value):
    return "—" if value is None else f"{value:+.1f} bps"


def format_report(report, verdict=None):
    if not isinstance(report, dict) or report.get("status") != "ok":
        return "績效暫時無法計算（帳本檢查未通過或讀取失敗），系統不會用不確定的數字。"
    events = report["realized_events"]
    lines = ["系統下單績效（手續費與證交稅以標準費率估算）",
             f"已實現損益 {_twd(events['net_twd'])} 元｜高點回落 {_twd(events['current_drawdown_twd'])} 元"
             f"｜連續虧損日 {events['current_consecutive_losing_exits']}"]
    trades = report["closed_trades"]
    if trades["trades"]:
        lines.append(f"已完成 {trades['trades']} 筆：賺 {trades['wins']}、賠 {trades['losses']}")
    positions = report["open_positions"]
    if positions:
        lines.append("持倉（成本占比）：")
        ordered = sorted(positions.items(), key=lambda kv: -(kv[1]["cost_weight"] or 0))
        for symbol, p in ordered[:10]:
            lines.append(f"{symbol} {p['shares']:,} 股｜成本 {_twd(p['cost_twd'])}｜{_pct(p['cost_weight'])}")
        if len(ordered) > 10:
            lines.append(f"另有 {len(ordered) - 10} 檔")
    else:
        lines.append("目前沒有持倉。")
    for side, word in (("buy", "買"), ("sell", "賣")):
        q = report["execution"][side]
        if not q["filled_orders"]:
            continue
        text = (f"{word}進成交 {q['filled_orders']} 筆｜比限價 {_bps(q['value_weighted_improvement_bps'])}"
                if side == "buy" else
                f"{word}出成交 {q['filled_orders']} 筆｜比限價 {_bps(q['value_weighted_improvement_bps'])}")
        text += f"｜比當日收盤滑價 {_bps(q.get('value_weighted_slippage_vs_close_bps'))}"
        if q.get("close_unpaired_orders"):
            text += f"（{q['close_unpaired_orders']} 筆缺收盤價）"
        lines.append(text)
    if report["unsettled_intents"]:
        lines.append(f"未結算：{len(report['unsettled_intents'])} 筆")
    if report["anomalies"]:
        lines.append(f"帳本異常未計入：{len(report['anomalies'])} 筆")
    if isinstance(verdict, dict) and verdict.get("status") in ("ok", "partial"):
        names = {"drawdown": "回撤 1 萬", "losing_sessions": "連 3 虧損日"}
        hit = "、".join(names.get(r, r) for r in verdict.get("reasons", []))
        lines.append(f"風控（只記錄不擋單）：{'會暫停新買單（' + hit + '）' if verdict.get('would_block_buys') else '未觸發'}")
    return "\n".join(lines)
