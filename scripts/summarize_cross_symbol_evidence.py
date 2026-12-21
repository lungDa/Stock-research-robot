"""Format a guarded research report as a compact Traditional Chinese Markdown summary."""
import argparse
from datetime import date
import json
from pathlib import Path
import re

from scripts.plan_twse_backfill import TWSE_QUERY, requested_pairs
from scripts.prepare_twse_replay_inputs import ARCHIVE_SHA256, _month
from scripts.verify_twse_raw_references import _bounded_file

STATUS = {
    "input_blocked": ("資料檢查未通過", "未產出績效。"),
    "evaluation_blocked": ("回測未完成", "未產出績效。請比對 JSON 的驗證結果與回測設定，再重新執行。"),
    "insufficient_oos_coverage": ("樣本外資料不足", "未產出績效。請先補足已驗證的樣本，不要為了出報告降低門檻。"),
    "descriptive_report_ready": ("已達描述性報告門檻", "本摘要不列報酬或策略排名。樣本達標不代表策略有效，也不是交易建議。"),
}
ISSUES = {
    "missing": "缺盤中資料",
    "checksum_mismatch": "盤中資料雜湊不符",
    "unreadable": "無法讀取盤中資料",
    "input_snapshot_rejected": "輸入檔不符合本地快照規則",
    "missing_reference": "缺日成交月報",
    "invalid_reference": "月報格式、月份或股票代號不符",
    "intraday_dates_missing_from_reference": "月報缺少盤中資料已出現的日期",
    "provenance_not_recorded": "未記錄月報來源",
    "provenance_invalid": "月報來源紀錄不符",
    "replay_validation_failed": "盤中資料核對未完成",
    "insufficient_common_sessions": "可共同驗證的交易日不足",
    "raw_manifest_invalid": "原檔清單無效或讀不到",
    "raw_entry_outside_scope": "原檔清單包含範圍外的股票或月份",
    "raw_entry_missing": "原檔清單缺項",
    "raw_file_unavailable": "原檔缺失或不可讀",
    "raw_report_invalid": "原檔格式或內容不符",
    "raw_reference_unavailable": "找不到原檔對應的匯入檔或來源紀錄",
    "raw_hash_mismatch": "原檔雜湊不符",
    "raw_reference_mismatch": "原檔重建結果與匯入檔不一致",
    "raw_provenance_mismatch": "原檔來源紀錄不符",
}


def _is_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _integer(value, field, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid evidence count: {field}")
    return value


def _blocker_line(row, names):
    issue = row.get("issue")
    label = ISSUES.get(issue, "其他資料問題（請查看原始 JSON）") if isinstance(issue, str) else "其他資料問題"
    file = row.get("file")
    symbol = row.get("symbol")
    place = None
    if isinstance(file, str) and file in names:
        place = file
    elif isinstance(symbol, str) and symbol in ARCHIVE_SHA256:
        place = symbol
    line = f"- `{place}`：{label}" if place else f"- {label}"
    dates = row.get("dates")
    if issue == "intraday_dates_missing_from_reference" and isinstance(dates, list):
        safe = sorted({d for d in dates if _is_date(d)})
        if safe:
            line += "：" + "、".join(safe[:5])
            if len(safe) > 5:
                line += f"（共 {len(safe)} 日，其餘見 JSON）"
    return line


def render_summary(report):
    if not isinstance(report, dict) or report.get("scope") != "cross_symbol_evidence_report" or report.get("tradable") is not False:
        raise ValueError("expected a non-tradable cross-stock evidence report")
    status = report.get("status")
    if not isinstance(status, str) or status not in STATUS:
        raise ValueError("unknown evidence status")
    evidence, checks = report.get("evidence"), report.get("preflight")
    if not isinstance(evidence, dict) or not isinstance(checks, dict) or not isinstance(evidence.get("recipe"), dict):
        raise ValueError("expected evidence recipe and preflight")
    recipe = evidence["recipe"]
    symbols, months = recipe.get("symbols"), recipe.get("months")
    if (not isinstance(symbols, list) or not symbols
            or any(not isinstance(s, str) or s not in ARCHIVE_SHA256 for s in symbols)
            or not isinstance(months, list) or not months
            or any(not isinstance(m, str) for m in months)):
        raise ValueError("invalid evidence stock/month scope")
    for month in months:
        _month(month)
    common = checks.get("common_dates_taipei")
    if not isinstance(common, list) or any(not _is_date(day) for day in common):
        raise ValueError("invalid common dates")
    key = evidence.get("id")
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("invalid evidence ID")

    peer_rule = recipe.get("peer_rule", "each")   # older reports predate v2
    if peer_rule not in ("each", "pooled"):
        raise ValueError("unknown peer rule")

    title, action = STATUS[status]
    lines = [
        "# 股海燈塔｜跨股驗證摘要",
        "",
        f"**{title}。** {action}",
        "",
        f"- 股票：{'、'.join(symbols)}",
        f"- 月份：{'、'.join(months)}",
        f"- 通過核對的共同交易日：{len(set(common))} 日",
        f"- 驗證編號：`{key[:12]}`（完整編號見原始 JSON）",
    ]
    if peer_rule == "pooled":
        lines += [
            "- 設計：v2（同儕訓練交易合計門檻、每筆交易等權排名），與 v1 分開報告",
            "",
            "v2 規則是在看過 v1 的棄權原因後提出，月份與 v1 最大視窗相同，資料已參與規則設計；"
            "結果只屬探索性、描述性研究，不是獨立樣本外確認，也不能作為實盤依據。",
        ]

    if status == "evaluation_blocked" and report.get("reason") == "below_v1_maximal_trades":
        lines += ["", "v2 的配對交易數低於 v1 最大視窗，依事先登記視為資料或程式異常，不作研究結論。"]

    if status == "input_blocked":
        blockers = checks.get("blockers")
        if not isinstance(blockers, list) or any(not isinstance(row, dict) for row in blockers):
            raise ValueError("invalid evidence blockers")
        names = {f"{s}.csv" for s in symbols}
        names.update(f"{s}-{m}{suffix}" for s in symbols for m in months for suffix in (".json", ".provenance.json"))
        if blockers:
            lines += ["", "## 未通過項目", *dict.fromkeys(_blocker_line(row, names) for row in blockers)]
        pairs = requested_pairs(report)
        if pairs:
            if any(s not in symbols or m not in months for s, m in pairs):
                raise ValueError("reference request outside evidence scope")
            lines += ["", "## 下一步：備齊或重新核對月報",
                      *[f"- {s}｜{m}：`{s}-{m}.csv`" for s, m in pairs],
                      "", f"從[證交所個股日成交資訊]({TWSE_QUERY})下載原檔，再用補檔流程核對。"]
        else:
            lines += ["", "下一步：先處理上方的資料問題，再重新驗證。"]
    elif status in {"insufficient_oos_coverage", "descriptive_report_ready"}:
        coverage = report.get("test_coverage_by_symbol")
        if not isinstance(coverage, dict):
            raise ValueError("missing test coverage")
        min_folds = _integer(recipe.get("min_test_folds"), "min_test_folds", minimum=1)
        min_trades = _integer(recipe.get("min_test_trades"), "min_test_trades", minimum=1)
        lines += ["", "## 樣本外覆蓋", f"每檔門檻：{min_folds} 個有效測試窗口、{min_trades} 筆配對交易。"]
        all_pass = True
        for symbol in symbols:
            row = coverage.get(symbol + ".TW")
            if not isinstance(row, dict):
                raise ValueError("missing stock test coverage")
            folds = _integer(row.get("evaluated_folds"), "evaluated_folds")
            trades = _integer(row.get("matched_test_trades"), "matched_test_trades")
            passes = folds >= min_folds and trades >= min_trades
            all_pass = all_pass and passes
            state = "達門檻" if passes else "未達門檻"
            single = row.get("evaluated_folds_single_active_peer")
            ceiling = row.get("matched_test_trades_upper_bound")
            extra = (f"；含棄權窗口的訊號上限 {ceiling} 筆" if type(ceiling) is int and ceiling >= trades else "")
            if peer_rule == "pooled" and type(single) is int and 0 <= single <= folds:
                extra += f"；其中 {single} 個窗口只有一檔同儕有訓練交易"
            lines.append(f"- {symbol}：{folds} 個窗口、{trades} 筆交易（{state}{extra}）")
        if all_pass != (status == "descriptive_report_ready"):
            raise ValueError("evidence status does not match stock coverage")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, help="JSON from guarded replay or staged backfill verification")
    args = parser.parse_args(argv)
    try:
        output = render_summary(json.loads(_bounded_file(args.evidence)))
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
