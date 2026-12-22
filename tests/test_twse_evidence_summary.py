import json

import pytest

from scripts import summarize_cross_symbol_evidence as ui


def _report(status):
    return dict(scope="cross_symbol_evidence_report", tradable=False, status=status,
                evidence={"id": "cd" * 32, "recipe": {"symbols": ["2002", "2303"],
                          "months": ["2024-05", "2024-06"], "min_test_folds": 3, "min_test_trades": 20}},
                preflight={"common_dates_taipei": ["2024-05-02", "2024-05-03"], "blockers": []})


def test_input_blocked_separates_missing_files_from_mismatches():
    report = _report("input_blocked")
    report["preflight"]["blockers"] = [
        {"issue": "missing_reference", "symbol": "2002", "file": "2002-2024-05.json"},
        {"issue": "raw_hash_mismatch", "symbol": "2303", "file": "2303-2024-06.json"},
        {"issue": "intraday_dates_missing_from_reference", "symbol": "2303",
         "file": "2303-2024-06.json", "dates": ["2024-06-03", "# untrusted"]},
    ]
    report["reference_requests"] = [
        {"symbol": "2002", "month": "2024-05", "twse_request_url": "https://untrusted.invalid"},
        {"symbol": "2303", "month": "2024-06"},
    ]
    r = ui.render_summary(report)
    assert "缺日成交月報" in r and "原檔雜湊不符" in r
    assert "日期：2024-06-03" in r and "未產出績效" in r
    assert all(filename in r for filename in ("2002-2024-05.csv", "2303-2024-06.csv"))
    assert ui.TWSE_QUERY in r and "untrusted" not in r


@pytest.mark.parametrize("status,heading", [
    ("insufficient_oos_coverage", "樣本外資料不足"),
    ("descriptive_report_ready", "已達描述性報告門檻"),
])
def test_coverage_only_never_exposes_pnl_or_selects_a_strategy(status, heading):
    report = _report(status)
    report["test_coverage_by_symbol"] = {
        "2002.TW": {"evaluated_folds": 3, "matched_test_trades": 20, "net_twd": "99999999"},
        "2303.TW": {"evaluated_folds": 2 if status.startswith("insufficient") else 3, "matched_test_trades": 21},
    }
    report["out_of_sample"] = {"choose": "do-not-copy", "net_twd": "99999999"}
    r = ui.render_summary(report)
    assert heading in r and "每檔門檻：3 個有效測試窗口、20 筆配對交易" in r
    assert ("未達門檻" in r) == status.startswith("insufficient")
    assert "99999999" not in r and "do-not-copy" not in r


def test_evaluation_blocked_has_no_recommendation_or_coverage():
    report = _report("evaluation_blocked")
    report["reason"] = "untrusted text"
    r = ui.render_summary(report)
    assert "回測未完成" in r and "未產出績效" in r
    assert "樣本外覆蓋" not in r and "untrusted text" not in r


@pytest.mark.parametrize("part", ["status", "tradable", "symbol", "date", "evidence_id"])
def test_invalid_report_rejected(part):
    r = _report("input_blocked")
    if part == "status":
        r["status"] = []
    elif part == "tradable":
        r["tradable"] = True
    elif part == "symbol":
        r["evidence"]["recipe"]["symbols"] = ["test-but-not-a-stock"]
    elif part == "date":
        r["preflight"]["common_dates_taipei"] = ["2024-06-99"]
    else:
        r["evidence"]["id"] = "malformed"
    with pytest.raises(ValueError):
        ui.render_summary(r)


def test_cli_writes_markdown_only_and_ignores_unsafe_paths(tmp_path, capsys):
    r = _report("input_blocked")
    r["preflight"]["blockers"].append({"issue": "unknown", "file": "/private/[file](https://unknown.invalid)"})
    src = tmp_path / "report.json"
    raw = json.dumps(r).encode()
    src.write_bytes(raw)
    assert ui.main([str(src)]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("# 股海燈塔") and "其他資料問題" in captured.out
    assert "/private" not in captured.out and captured.err == ""
    assert src.read_bytes() == raw


def test_claim_of_sample_readiness_requires_both_stocks_to_pass():
    report = _report("descriptive_report_ready")
    report["test_coverage_by_symbol"] = {
        "2002.TW": {"evaluated_folds": 3, "matched_test_trades": 20},
        "2303.TW": {"evaluated_folds": 3, "matched_test_trades": 19},
    }
    with pytest.raises(ValueError, match="status does not match"):
        ui.render_summary(report)


def test_upper_bound_never_passes_the_gate():
    """18 evaluated trades with a 35-trade ceiling stays below a 20-trade gate."""
    report = _report("insufficient_oos_coverage")
    report["test_coverage_by_symbol"] = {
        "2002.TW": {"evaluated_folds": 3, "matched_test_trades": 18, "matched_test_trades_upper_bound": 35},
        "2303.TW": {"evaluated_folds": 3, "matched_test_trades": 20, "matched_test_trades_upper_bound": 20},
    }
    r = ui.render_summary(report)
    assert "18 筆交易（未達門檻；含棄權窗口的訊號上限 35 筆）" in r
    report["status"] = "descriptive_report_ready"
    with pytest.raises(ValueError):
        ui.render_summary(report)


def test_v2_summary_names_the_design_and_discloses_data_reuse():
    report = _report("insufficient_oos_coverage")
    report["evidence"]["recipe"]["peer_rule"] = "pooled"
    report["test_coverage_by_symbol"] = {
        "2002.TW": {"evaluated_folds": 3, "matched_test_trades": 18, "evaluated_folds_single_active_peer": 2},
        "2303.TW": {"evaluated_folds": 3, "matched_test_trades": 20, "evaluated_folds_single_active_peer": 0},
    }
    r = ui.render_summary(report)
    assert "v2（同儕訓練交易合計門檻" in r and "不是獨立樣本外確認" in r
    assert "其中 2 個窗口只有一檔同儕有訓練交易" in r
    report["evidence"]["recipe"]["peer_rule"] = "other"
    with pytest.raises(ValueError):
        ui.render_summary(report)
