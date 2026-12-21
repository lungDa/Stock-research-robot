from scripts import v2_registered_metrics as v2


def _row(delta, sel="100", base="50"):
    case = lambda net: {"trades": 3, "net_twd": net}
    return {"selected": {"0": case(sel), "10": case(sel)}, "baseline": {"0": case(base), "10": case(base)},
            "net_delta_twd_by_slippage_bps": {"0": delta, "10": delta}}


def _recipe(rule="pooled"):
    from scripts.report_cross_symbol_evidence import V2_REGISTERED
    return {"symbols": V2_REGISTERED["symbols"], "months": V2_REGISTERED["months"], "train_sessions": 20,
            "test_sessions": 5, "min_train_trades": 5, "min_test_folds": 3, "min_test_trades": 20,
            "peer_rule": rule}


def _report(deltas, status="descriptive_report_ready", rule="pooled"):
    return {"status": status, "evidence": {"recipe": _recipe(rule)},
            "test_coverage_by_symbol": {f"{i}.TW": {"evaluated_folds": 3, "matched_test_trades": 20}
                                        for i in (2002, 2303, 2330)},
            "out_of_sample": {"pooled_out_of_sample_by_symbol": {
                f"{i}.TW": _row(d) for i, d in zip((2002, 2303, 2330), deltas)}}}


def test_reading_rules_are_the_registered_ones():
    assert "方向一致改善" in v2.render(_report(["1", "2", "3"]))
    assert "結果不一致" in v2.render(_report(["1", "-2", "3"]))
    assert "未觀察到" in v2.render(_report(["0", "-2", "-3"]))
    assert "（主要）" in v2.render(_report(["1", "2", "3"]))


def test_only_a_passing_v2_report_shows_performance():
    assert "不列績效" in v2.render(_report(["1", "2", "3"], status="insufficient_oos_coverage"))
    assert "不列績效" in v2.render(_report(["1", "2", "3"], rule="each"))


def test_custom_or_short_reports_never_show_performance_and_missing_metric_is_not_read():
    custom = _report(["1", "2", "3"])
    custom["evidence"]["recipe"]["months"] = custom["evidence"]["recipe"]["months"][:-1]
    assert "不列績效" in v2.render(custom)
    short = _report(["1", "2", "3"])
    short["test_coverage_by_symbol"]["2330.TW"]["matched_test_trades"] = 19
    assert "不列績效" in v2.render(short)
    assert v2.reading([]) .startswith("無法判讀")
    missing = _report(["1", "2", "3"])
    del missing["out_of_sample"]["pooled_out_of_sample_by_symbol"]["2330.TW"]
    assert "不作判讀" in v2.render(missing)
