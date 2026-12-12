"""MOPS quarterly summaries and the single-quarter 'what changed' summary."""
import pytest

from app.providers import mops_bulk as mb
from app.providers import quarterly_financials as qf
from app.services import earnings_change as ec
from jobs import refresh_quarterly_financials as job

GENERAL = ("<tr class='tblHead'><th>公司<br>代號</th><th>公司名稱</th><th>營業收入</th><th>營業成本</th>"
           "<th>營業毛利（毛損）淨額</th><th>營業利益（損失）</th><th>本期淨利（淨損）</th>"
           "<th>淨利（淨損）歸屬於母公司業主</th><th>基本每股盈餘（元）</th></tr>")
BANK = ("<tr class='tblHead'><th>公司代號</th><th>公司名稱</th><th>利息淨收益</th><th>本期稅後淨利（淨損）</th>"
        "<th>淨利（損）歸屬於母公司業主</th><th>基本每股盈餘（元）</th></tr>")


def page(market="上市", season="第三季", extra=""):
    rows = "".join(f"<tr><td>{1100 + i}</td><td>公司{i}</td><td>1,000</td><td>600</td><td>400</td>"
                   f"<td>200</td><td>150</td><td>140</td><td>1.40</td></tr>" for i in range(120))
    return (f"<html><body><table><tr><td>{market}公司{season}資料</td></tr></table>"
            "<table><tr><td>單位：新台幣仟元</td></tr></table>"
            f"<table class='hasBorder'>{GENERAL}{rows}{extra}</table>"
            f"<table class='hasBorder'>{BANK}<tr><td>2801</td><td>彰銀</td><td>22,964</td><td>9,000</td>"
            "<td>9,000</td><td>0.85</td></tr></table></body></html>")


def test_parse_keeps_general_columns_and_blanks_bank_margins():
    rows = qf.parse(page(), "sii", 2026, "03")
    assert rows["1100"] == {"sector": "general", "revenue": 1000.0, "gross_profit": 400.0, "operating_income": 200.0,
                            "net_income": 150.0, "net_income_parent": 140.0, "eps": 1.4}
    assert rows["2801"]["sector"] == "other" and rows["2801"]["gross_profit"] is None
    assert rows["2801"]["net_income"] == 9000.0 and rows["2801"]["eps"] == 0.85


@pytest.mark.parametrize("html", [page(market="上櫃"), page(season="第二季"),
                                  page().replace("單位：新台幣仟元", "單位：元")])
def test_parse_rejects_wrong_caption_or_unit(html):
    with pytest.raises(mb.ContractError):
        qf.parse(html, "sii", 2026, "03")


def test_form_carries_season():
    assert mb.form_for("t163sb04", "otc", 2026, "02")["season"] == "02"
    assert mb.form_for("t163sb04", "otc", 2026)["season"] == "04"
    with pytest.raises(ValueError):
        mb.form_for("t163sb04", "otc", 2026, "05")


def cum(rev, gp, op, ni, eps, sector="general"):
    return {"sector": sector, "revenue": rev, "gross_profit": gp, "operating_income": op,
            "net_income": ni, "net_income_parent": ni, "eps": eps}


def test_single_quarter_from_cumulative_never_crosses_years():
    data = {(2026, 1): cum(100, 40, 20, 10, 1.0), (2026, 2): cum(230, 95, 50, 25, 2.5),
            (2026, 3): cum(390, 165, 90, 45, 4.5), (2025, 4): cum(380, 150, 80, 40, 4.0)}
    s = ec.single_quarters(data)
    assert s[(2026, 3)]["revenue"] == 160 and s[(2026, 2)]["revenue"] == 130
    assert s[(2026, 1)]["revenue"] == 100
    assert s[(2025, 4)]["revenue"] is None  # 2025Q3 cumulative missing


def test_summary_growth_margins_ttm_and_sign_changes():
    data = {(2025, 1): cum(100, 30, 10, -5, -0.5), (2025, 2): cum(200, 60, 20, 0, 0.0),
            (2025, 3): cum(300, 90, 30, 5, 0.5), (2025, 4): cum(400, 120, 40, 10, 1.0),
            (2026, 1): cum(120, 48, 24, 12, 1.2)}
    s = ec.summary("1101.TW", data)
    assert s["quarter"] == "2026Q1" and s["eps_basis"] == "單季申報"
    assert s["yoy"]["revenue"] == pytest.approx(0.2)
    assert s["yoy"]["net_income"] == "轉盈" and s["yoy"]["eps"] == "轉盈"
    assert s["yoy"]["margin_pp"]["gross_margin"] == pytest.approx(10.0)  # 40% vs 30%
    assert s["qoq"]["revenue"] == pytest.approx(0.2)  # 2025Q4 single = 100
    assert s["ttm_eps"] == pytest.approx(0.5 + 0.5 + 0.5 + 1.2)
    assert s["ttm_gross_margin"] == pytest.approx((30 + 30 + 30 + 48) / (100 + 100 + 100 + 120))
    text = ec.format_summary(s, "1101／上市")
    assert "年增：營收 +20.0%｜淨利 轉盈｜EPS 轉盈｜毛利率 +10.0pp" in text


def test_bank_summary_has_no_margins_and_missing_prior_is_said():
    data = {(2026, 1): cum(100, None, None, 30, 0.8, sector="other")}
    s = ec.summary("2801.TW", data)
    text = ec.format_summary(s)
    assert "毛利率" not in text and "年增：缺前期資料" in text


def test_load_reads_snapshots_by_market():
    store = {qf.snapshot_key("TWO", 2026, "03"): {"rows": {"6488": cum(1, 1, 1, 1, 1.0)}}}
    rows = ec.load("6488.TWO", quarters=2, read=lambda keys: {k: store.get(k) for k in keys}, latest=(2026, 3))
    assert list(rows) == [(2026, 3)] and rows[(2026, 3)]["_verified"] is False


def test_quarters_list_and_job_stops_on_download_failure(monkeypatch):
    from datetime import date, datetime
    assert job.quarters(date(2026, 12, 12), 3) == [(2026, 3), (2026, 2), (2026, 1)]
    assert job.quarters(date(2027, 2, 1), 2) == [(2026, 4), (2026, 3)]
    calls = []

    def download(typek, year, season):
        calls.append((typek, year, season))
        if typek == "otc":
            raise mb.ContractError("No direct successful response")
        return page(season=qf.SEASON_LABEL[season])

    now = datetime(2026, 12, 12, 21, 0)
    result = job.run(max_requests=5, now=now, download=download, pause=0)
    assert result["downloaded"] == 1 and result["failed"] == 1 and result["stopped"] == "download_failed"
    from app.db import get
    assert get(qf.snapshot_key("TW", 2026, "03"))["rows"]["1100"]["eps"] == 1.4


def test_verify_rejects_a_year_the_server_ignored_and_shrinking_cumulatives():
    from app.db import put
    rows = qf.parse(page(), "sii", 2026, "03")
    put(qf.snapshot_key("TW", 2025, "03"), {"rows": rows})
    assert job.verify("TW", 2026, 3, rows) == ("same_as_other_year", False)
    bigger = {c: {**r, "revenue": (r["revenue"] or 0) * 2} for c, r in rows.items()}
    put(qf.snapshot_key("TW", 2026, "02"), {"rows": bigger})
    changed = {c: {**r, "eps": 9.9} for c, r in rows.items()}
    assert job.verify("TW", 2026, 3, changed) == ("cumulative_shrank", False)


def test_changed_page_is_a_failure_not_a_skip():
    from datetime import datetime
    broken = page().replace("營業收入", "營收合計").replace("基本每股盈餘（元）", "EPS").replace("本期淨利（淨損）", "x")
    r = job.run(max_requests=1, now=datetime(2026, 12, 12, 21), download=lambda *a: broken, pause=0)
    assert r["failed"] == 1 and r["status"] == "partial"
    empty = "<html><body>查無資料</body></html>"
    r = job.run(max_requests=1, now=datetime(2026, 12, 12, 21), download=lambda *a: empty, pause=0)
    assert r["skipped"] == 1 and r["failed"] == 0


def test_reverify_quarantines_and_verifies_after_neighbours_arrive():
    from app.db import get, put
    rows = qf.parse(page(), "sii", 2026, "03")
    put(qf.snapshot_key("TW", 2026, "03"), {"rows": rows, "year_verified": False})
    keep = [(2026, 3), (2026, 2), (2025, 3)]
    smaller = {c: {**r, "revenue": (r["revenue"] or 0) / 2, "eps": 0.5} for c, r in rows.items()}
    put(qf.snapshot_key("TW", 2026, "02"), {"rows": smaller})
    assert job.reverify("TW", keep) >= 1
    assert get(qf.snapshot_key("TW", 2026, "03"))["year_verified"] is True
    put(qf.snapshot_key("TW", 2025, "03"), {"rows": rows})  # identical table under another year
    job.reverify("TW", keep)
    assert get(qf.snapshot_key("TW", 2025, "03"))["quarantined"] is True
    assert get(qf.snapshot_key("TW", 2026, "03"))["quarantined"] is True
    store = {k: get(k) for k in [qf.snapshot_key("TW", y, f"{q:02d}") for y, q in keep]}
    assert ec.load("1100.TW", quarters=3, read=lambda ks: {k: store.get(k) for k in ks}, latest=(2026, 3)) == {
        (2026, 2): {**smaller["1100"], "_verified": False}}


def test_run_quarantines_both_snapshots_when_the_server_ignores_the_year():
    from datetime import datetime
    from app.db import get

    def download(typek, year, season):  # same table for every year of a season
        return page(season=qf.SEASON_LABEL[season]) if typek == "sii" else "查無資料"

    result = job.run(max_requests=10, now=datetime(2026, 12, 12, 21), download=download, pause=0)
    assert result["failed"] == 1  # 2025Q3 collided with the stored 2026Q3
    assert get(qf.snapshot_key("TW", 2025, "03"))["quarantined"] is True
    assert get(qf.snapshot_key("TW", 2026, "03"))["quarantined"] is True
    assert get(qf.snapshot_key("TW", 2026, "03"))["year_verified"] is False


def test_unverified_flag_follows_every_cumulative_behind_the_numbers():
    rows = {(2026, 3): cum(300, 120, 60, 45, 3.0), (2026, 2): cum(200, 80, 40, 30, 2.0),
            (2025, 3): cum(270, 108, 54, 40, 2.7), (2025, 2): cum(180, 72, 36, 27, 1.8)}
    verified = {k: {**v, "_verified": True} for k, v in rows.items()}
    assert ec.summary("2330.TW", verified)["unverified"] is False
    verified[(2025, 2)]["_verified"] = False  # only the YoY base's prior cumulative is unverified
    assert ec.summary("2330.TW", verified)["unverified"] is True
