"""Material news and insider transfer filings: parsing, dedupe, baseline and LINE delivery."""
import pytest

from app.services import disclosures as d
from jobs import watch_disclosures as job

MATERIAL_TW = {"出表日期": "1151212", "發言日期": "1151211", "發言時間": "20006", "公司代號": "3443",
               "公司名稱": "創意", "主旨 ": "本公司海外第一次無擔保轉換公司債完成訂價", "符合條款": "第51款",
               "事實發生日": "1151210", "說明": "1.事實發生日:115/12/10"}
MATERIAL_TWO = {"Date": "1151212", "發言日期": "1151211", "發言時間": "70003", "SecuritiesCompanyCode": "6488",
                "CompanyName": "環球晶", "主旨": "公告本公司董事會決議\r\n發放現金股利", "符合條款": "第14款",
                "事實發生日": "1151211", "說明": "董事會決議"}
INSIDER_TW = {"出表日期": "1151211", "公司代號": "3535", "公司名稱": "晶彩科", "申報人身分": "董事本人",
              "姓名": "由田新技股份有限公司", "預定轉讓方式及股數-轉讓方式": " 一般交易(每日得轉讓股數限制)",
              "預定轉讓方式及股數-轉讓股數": " 3000000", "每日於盤中交易最大得轉讓股數": "109052", "受讓人": "",
              "目前持有股數-自有持股": "8971272", "預定轉讓總股數-保留運用決定權信託股數": "0",
              "預定轉讓後持股-自有持股": "5971272", "有效轉讓期間": "1151214~1160113"}
TPEX_EMPTY = {"Date": "1151211", "SecuritiesCompanyCode": "", "CompanyName": "", "申請人身分": "", "姓名": "",
              "預定轉讓方式及股數-轉讓方式": "", "預定轉讓方式及股數-轉讓股數": ""}


def test_parse_material_both_markets_and_tags():
    tw = d.parse_material(MATERIAL_TW, "TW")
    assert tw["symbol"] == "3443.TW" and tw["published"] == "2026-12-11 02:00" and tw["tags"] == ["增減資"]
    two = d.parse_material(MATERIAL_TWO, "TWO")
    assert two["symbol"] == "6488.TWO" and two["published"] == "2026-12-11 07:00"
    assert two["subject"] == "公告本公司董事會決議 發放現金股利" and set(two["tags"]) == {"股利", "董事會"}
    assert d.parse_material({**MATERIAL_TW, "公司代號": ""}, "TW") is None


def test_parse_insider_is_a_plan_with_shares_and_dates():
    e = d.parse_insider(INSIDER_TW, "TW")
    assert e["planned_shares"] == 3000000 and e["period"] == "2026-12-14～2027-01-13"
    text = d.format_event(e)
    assert "內部人轉讓申報" in text and "預定轉讓 3,000,000 股（3,000 張）" in text and "賣出" not in text
    assert d.parse_insider(TPEX_EMPTY, "TWO") is None


def loader_for(feeds):
    def load(url):
        for (kind, market), feed_url in d.FEEDS.items():
            if url == feed_url:
                rows = feeds.get((kind, market), [])
                if not rows:
                    raise d.__dict__.get("ResourceLimitError", RuntimeError)("沒有取得完整市場紀錄")
                return {"records": rows, "complete": True}
        raise AssertionError(url)
    return load


def test_fetch_rejects_a_changed_format():
    bad = [{"foo": "bar", "公司代號": "2330"}] * 10
    with pytest.raises(ValueError, match="格式異常"):
        d.fetch("material", "TW", loader_for({("material", "TW"): bad}))
    assert d.fetch("insider", "TWO", loader_for({("insider", "TWO"): [TPEX_EMPTY]})) == ([], True)


def test_ingest_dedupes_and_tracks_revisions():
    e = d.parse_material(MATERIAL_TW, "TW")
    first = d.ingest([e])
    assert len(first) == 1 and d.ingest([e]) == []
    revised = d.parse_material({**MATERIAL_TW, "說明": "更正後內容"}, "TW")
    assert d.ingest([revised]) == first
    assert d.recent("material", "3443.TW")[0]["revised"] is True


def test_job_baselines_then_pushes_only_new_watchlist_matches(monkeypatch):
    sent = []
    monkeypatch.setattr(job, "recipients", lambda: {"Ualice": {"6488.TWO"}, "Ubob": {"2330.TW"}})
    feeds = {("material", "TW"): [MATERIAL_TW]}
    first = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert first["feeds"]["material:TW"]["status"] == "baseline" and sent == []
    feeds[("material", "TWO")] = [MATERIAL_TWO]
    second = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    # An empty first answer is a valid baseline, so a notice that appears later is new.
    assert second["queued"] == 1 and sent[0][0] == "Ualice"
    newer = {**MATERIAL_TWO, "發言時間": "143000", "主旨": "澄清媒體報導"}
    feeds[("material", "TWO")] = [MATERIAL_TWO, newer]
    third = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert third["queued"] == 1 and len(sent) == 2
    user, text, key = sent[1]
    assert user == "Ualice" and "澄清媒體報導" in text and "14:30" in text and key != sent[0][2]
    fourth = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert fourth["queued"] == 0 and len(sent) == 2


def test_failed_push_keeps_the_same_retry_key_then_gives_up(monkeypatch):
    e = d.parse_material(MATERIAL_TW, "TW")
    ids = d.ingest([e])
    d.queue(ids, {"Ualice": {"3443.TW"}})
    keys = []

    def boom(user, text, key):
        keys.append(key)
        raise RuntimeError("line down")

    for _ in range(5):
        assert d.send_pending(boom, 100)["failed"] == 1
    assert len(set(keys)) == 1
    assert d.send_pending(boom, 100) == {"sent": 0, "failed": 0}


def test_quota_floor_stops_sending():
    ids = d.ingest([d.parse_material(MATERIAL_TW, "TW")])
    d.queue(ids, {"Ualice": {"3443.TW"}})
    assert d.send_pending(lambda *a: None, 5)["stopped"] == "line_quota"


def test_chunk_splits_on_whole_events():
    pages = d.chunk(["a" * 3000, "b" * 3000])
    assert len(pages) == 2 and pages[0] == "a" * 3000


def test_line_commands(monkeypatch):
    from app.channels import commands
    assert commands.parse("重大訊息 2330") == ("重大訊息", "2330")
    assert commands.parse("內部人轉讓2330") == ("內部人", "2330")
    assert commands.parse("財報 2330") == ("財報", "2330")
    d.ingest([d.parse_insider(INSIDER_TW, "TW")])
    assert "內部人轉讓申報" in commands.handle("Ualice", "內部人 3535")
    assert "沒有重大訊息" in commands.handle("Ualice", "重大訊息 3535")
    assert "尚無季度財報" in commands.handle("Ualice", "財報 3535")
