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
    partial = bool(report["anomalies"])
    lines = ["系統下單績效（手續費與證交稅以標準費率估算）"]
    if partial:
        lines.append(f"注意：{len(report['anomalies'])} 筆帳本異常未計入，以下只依可驗證的紀錄試算。")
    lines += [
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
        lines.append("可驗證紀錄中沒有已結算持倉。" if partial or report["unsettled_intents"] else "目前沒有持倉。")
    for side, word in (("buy", "買"), ("sell", "賣")):
        q = report["execution"][side]
        if not q["filled_orders"]:
            continue
        text = (f"{word}{'進' if side == 'buy' else '出'}成交 {q['filled_orders']} 筆"
                f"｜比限價改善 {_bps(q['value_weighted_improvement_bps'])}（正＝較好）"
                f"｜比當日收盤滑價 {_bps(q.get('value_weighted_slippage_vs_close_bps'))}（正＝較差）")
        if q.get("close_unpaired_orders"):
            text += f"，{q['close_unpaired_orders']} 筆沒有收盤價可比"
        lines.append(text)
    recent = report.get("recent_fills") or []
    if recent:
        lines.append("最近成交（均價對當日收盤，正＝較差）：")
        for f in recent[-5:]:
            word = "買" if f["side"] == "buy" else "賣"
            close = f"收盤 {Decimal(f['close']):,.2f}｜{_bps(f['slippage_vs_close_bps'])}" if f.get("close") else "沒有收盤價可比"
            lines.append(f"{f['date'][5:]} {f['symbol']} {word} {f['shares']:,} 股 均價 {Decimal(f['average']):,.2f}｜{close}")
    sim = report.get("simulation") or {}
    if sim.get("settled_orders"):
        o = sim["outcomes"]
        line = (f"模擬對照（分鐘線觸價模型）：可比 {sim['paired_orders']}/{sim['settled_orders']} 筆"
                f"｜都成交 {o['both_filled']}｜部分 {o['partial']}｜穿價未成 {o['through_unfilled']}"
                f"｜觸價未成 {o['touched_unfilled']}｜未觸價 {o['not_touched']}")
        if o["filled_not_touched"]:
            line += f"｜未觸價卻成交 {o['filled_not_touched']}（待查）"
        lines.append(line)
        vw = sim.get("value_weighted_fill_vs_vwap_bps") or {}
        if vw.get("buy") is not None or vw.get("sell") is not None:
            lines.append(f"成交均價對當日均價：買 {_bps(vw.get('buy'))}｜賣 {_bps(vw.get('sell'))}（正＝較好）")
    prices = report["execution"].get("close_prices")
    if prices in ("partial", "unavailable"):
        lines.append("收盤價" + ("部分讀取失敗" if prices == "partial" else "暫時讀不到") + "，滑價只算讀到的部分。")
    if report["unsettled_intents"]:
        lines.append(f"未結算：{len(report['unsettled_intents'])} 筆")
    if isinstance(verdict, dict) and verdict.get("status") in ("ok", "partial"):
        names = {"drawdown": "回撤 1 萬", "losing_sessions": "連 3 虧損日"}
        hit = "、".join(names.get(r, r) for r in verdict.get("reasons", []))
        state = ('會暫停新買單（' + hit + '）') if verdict.get('would_block_buys') else '未觸發'
        if verdict.get("status") == "partial":
            state += "（資料不完整，僅依有效帳本試算）"
        lines.append(f"風控（只記錄不擋單）：{state}")
    return "\n".join(lines)
