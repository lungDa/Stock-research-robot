from app.services.line_cards import visible_text
"""Material news and insider transfer filings: parsing, dedupe, baseline and LINE delivery."""
import time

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
    other_second = d.parse_material({**MATERIAL_TWO, "發言時間": "70004"}, "TWO")
    assert other_second["event_key"] != two["event_key"]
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
                return list(feeds.get((kind, market), []))
        raise AssertionError(url)
    return load


def test_fetch_rejects_a_changed_format():
    bad = [{"foo": "bar", "公司代號": "2330"}] * 10
    with pytest.raises(ValueError, match="格式異常"):
        d.fetch("material", "TW", loader_for({("material", "TW"): bad}))
    renamed = [{"Code": "2330", "主旨": "x", "發言日期": "1151211"}] * 3
    with pytest.raises(ValueError, match="格式異常"):
        d.fetch("material", "TW", loader_for({("material", "TW"): renamed}))
    assert d.fetch("insider", "TWO", loader_for({("insider", "TWO"): [TPEX_EMPTY]})) == ([], True)


def test_ingest_dedupes_tracks_revisions_and_supersedes_unsent():
    e = d.parse_material(MATERIAL_TW, "TW")
    who = {"Ualice": {"3443.TW"}}
    first = d.ingest([e], who)
    assert len(first) == 1 and d.ingest([e], who) == []
    revised = d.parse_material({**MATERIAL_TW, "說明": "更正後內容"}, "TW")
    assert d.ingest([revised], who) == first
    assert d.recent("material", "3443.TW")[0]["revised"] is True
    pages = []
    d.send_pending(lambda u, t, k: pages.append(t), 100)
    assert len(pages) == 1 and visible_text(pages[0]).count("海外第一次") == 1 and "（更正）" in visible_text(pages[0])


def test_event_and_delivery_are_one_transaction(monkeypatch):
    from app.services import disclosures as mod
    e = d.parse_material(MATERIAL_TW, "TW")
    real = mod.format_event
    monkeypatch.setattr(mod, "format_event", lambda payload: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        d.ingest([e], {"Ualice": {"3443.TW"}})
    monkeypatch.setattr(mod, "format_event", real)
    assert d.recent("material", "3443.TW") == []  # rolled back together
    assert len(d.ingest([e], {"Ualice": {"3443.TW"}})) == 1


def test_job_baselines_then_pushes_only_new_watchlist_matches(monkeypatch):
    sent = []
    monkeypatch.setattr(job, "recipients", lambda: {"Ualice": {"6488.TWO"}, "Ubob": {"2330.TW"}})
    feeds = {("material", "TW"): [MATERIAL_TW]}
    first = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert first["feeds"]["material:TW"]["status"] == "baseline" and sent == []
    feeds[("material", "TWO")] = [MATERIAL_TWO]
    second = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    # An empty first answer is a valid baseline, so a notice that appears later is new.
    assert second["new_or_revised"] == 1 and sent[0][0] == "Ualice"
    newer = {**MATERIAL_TWO, "發言時間": "143000", "主旨": "澄清媒體報導"}
    feeds[("material", "TWO")] = [MATERIAL_TWO, newer]
    third = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert third["new_or_revised"] == 1 and len(sent) == 2
    user, text, key = sent[1]
    assert user == "Ualice" and "澄清媒體報導" in visible_text(text) and "14:30" in visible_text(text) and key != sent[0][2]
    fourth = job.run(loader=loader_for(feeds), push=lambda u, t, k: sent.append((u, t, k)), quota=lambda: 200)
    assert fourth["new_or_revised"] == 0 and len(sent) == 2


def test_failed_push_keeps_the_same_retry_key_then_gives_up(monkeypatch):
    e = d.parse_material(MATERIAL_TW, "TW")
    d.ingest([e], {"Ualice": {"3443.TW"}})
    keys = []

    def boom(user, text, key):
        keys.append(key)
        raise RuntimeError("line down")

    for _ in range(5):
        assert d.send_pending(boom, 100)["failed"] == 1
    assert len(set(keys)) == 1
    assert d.send_pending(boom, 100)["failed"] == 0 and len(keys) == 5


def test_quota_floor_stops_sending():
    d.ingest([d.parse_material(MATERIAL_TW, "TW")], {"Ualice": {"3443.TW"}})
    assert d.send_pending(lambda *a: None, 5)["stopped"] == "line_quota"


def test_unsubscribed_and_stale_rows_are_not_sent():
    from datetime import datetime, timedelta, timezone
    d.ingest([d.parse_material(MATERIAL_TW, "TW")], {"Ualice": {"3443.TW"}, "Ubob": {"3443.TW"}})
    sent = []
    r = d.send_pending(lambda u, t, k: sent.append(u), 100, allowed=lambda u, sym: u == "Ubob")
    assert sent == ["Ubob"] and r["dropped"] == 1
    d.ingest([d.parse_material({**MATERIAL_TW, "主旨 ": "另一則"}, "TW")], {"Ualice": {"3443.TW"}})
    later = datetime.now(timezone.utc) + timedelta(hours=49)
    assert d.send_pending(lambda *a: sent.append("x"), 100, now=later)["expired"] == 1


def test_incomplete_first_answer_does_not_baseline(monkeypatch):
    monkeypatch.setattr(job, "recipients", lambda: {})
    def partial(url):
        return {"records": [MATERIAL_TW], "complete": False}  # an explicit partial answer
    r = job.run(loader=partial, push=lambda *a: None, quota=lambda: 200)
    assert r["feeds"]["material:TW"]["status"] == "waiting_complete_baseline"
    assert not d.feed_state("material", "TW").get("baselined")


def test_dry_run_stores_nothing(monkeypatch):
    monkeypatch.setattr(job, "recipients", lambda: (_ for _ in ()).throw(AssertionError("not needed")))
    r = job.run(dry_run=True, loader=loader_for({("material", "TW"): [MATERIAL_TW]}))
    assert r["feeds"]["material:TW"]["status"] == "preview" and d.recent("material", "3443.TW") == []


def test_main_hides_exception_details(monkeypatch, capsys):
    monkeypatch.setattr(job, "run", lambda **k: (_ for _ in ()).throw(RuntimeError("Ualice secret text")))
    with pytest.raises(SystemExit):
        job.main([])
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "Ualice" not in out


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


@pytest.mark.parametrize("rows,err", [
    ([{"Date": "1151211", "SecuritiesCompanyCode": ""}], "格式異常"),  # placeholder missing expected columns
    ([{"Code": "2330", "Subject": "x", "發言日期": "1151211"}], "格式異常"),  # one renamed row
])
def test_small_changed_answers_fail(rows, err):
    with pytest.raises(ValueError, match=err):
        d.fetch("insider", "TWO", loader_for({("insider", "TWO"): rows}))


def test_truncated_body_raises_instead_of_looking_empty(monkeypatch):
    import json as _json
    from app.providers import bounded_http
    monkeypatch.setattr(bounded_http, "fetch_json", lambda *a, **k: _json.loads("["))
    with pytest.raises(ValueError):
        d.fetch("material", "TW")
    monkeypatch.setattr(bounded_http, "fetch_json", lambda *a, **k: [])
    assert d.fetch("material", "TW") == ([], True)


def test_correction_after_a_quota_stop_replaces_the_unsent_original():
    who = {"Ualice": {"3443.TW"}}
    d.ingest([d.parse_material(MATERIAL_TW, "TW")], who)
    assert d.send_pending(lambda *a: None, 5)["stopped"] == "line_quota"
    d.ingest([d.parse_material({**MATERIAL_TW, "說明": "更正"}, "TW")], who)
    pages = []
    r = d.send_pending(lambda u, t, k: pages.append(t), 100)
    assert r["sent"] == 1 and len(pages) == 1 and "（更正）" in visible_text(pages[0])


def test_load_retries_one_timeout_then_raises_on_the_second(monkeypatch):
    import requests
    from app.providers import bounded_http
    calls, pauses = [], []

    def slow_then_ok(url, **kw):
        calls.append(kw["socket_timeout"])
        if len(calls) == 1:
            raise requests.ReadTimeout("slow")
        return [MATERIAL_TWO]

    monkeypatch.setattr(bounded_http, "fetch_json", slow_then_ok)
    assert d._load(d.FEEDS[("material", "TWO")], sleep=pauses.append) == [MATERIAL_TWO]
    assert len(calls) == 2 and calls[0] == (5, 15) and pauses == [d.RETRY_PAUSE]

    calls.clear()
    monkeypatch.setattr(bounded_http, "fetch_json",
                        lambda url, **kw: calls.append(1) or (_ for _ in ()).throw(requests.ReadTimeout("down")))
    with pytest.raises(requests.ReadTimeout):
        d._load(d.FEEDS[("insider", "TWO")], sleep=lambda s: None)
    assert len(calls) == d.LOAD_ATTEMPTS


def test_load_does_not_retry_a_bad_answer(monkeypatch):
    from app.providers import bounded_http
    calls = []
    monkeypatch.setattr(bounded_http, "fetch_json",
                        lambda url, **kw: calls.append(1) or (_ for _ in ()).throw(ValueError("bad json")))
    with pytest.raises(ValueError):
        d._load(d.FEEDS[("material", "TW")], sleep=lambda s: None)
    assert calls == [1]




def test_slow_feed_is_a_warning_until_its_last_success_is_too_old(monkeypatch, capsys):
    import requests
    monkeypatch.setattr(job, "recipients", lambda: {})
    good = loader_for({("material", "TW"): [MATERIAL_TW]})
    outage = {"on": False}

    def flaky(url):
        if url == d.FEEDS[("insider", "TWO")] and outage["on"]:
            raise requests.ReadTimeout("slow")
        return good(url)

    real_run = job.run

    def run_once():
        return real_run(loader=flaky, push=lambda *a: None, quota=lambda: 200)

    assert run_once()["status"] == "finished"  # every feed succeeds once
    capsys.readouterr()
    outage["on"] = True
    recent = run_once()
    assert recent["status"] == "partial" and recent["stale"] == []
    assert recent["feeds"]["insider:TWO"]["error"] == "ReadTimeout"
    assert "::warning::insider:TWO fetch failed (ReadTimeout)" in capsys.readouterr().out
    monkeypatch.setattr(job, "run", lambda **k: recent)
    job.main([])  # recent success: reported, not a failed run

    d.save_state("insider", "TWO", last_success_at=time.time() - (job.STALE_AFTER_HOURS * 3600 + 60))
    old = run_once()
    assert old["stale"] == ["insider:TWO"]
    monkeypatch.setattr(job, "run", lambda **k: old)
    with pytest.raises(SystemExit):
        job.main([])


def test_a_feed_that_never_succeeded_fails_the_run(monkeypatch):
    import requests
    monkeypatch.setattr(job, "recipients", lambda: {})
    def down(url):
        raise requests.ConnectionError("down")
    r = job.run(loader=down, push=lambda *a: None, quota=lambda: 200)
    assert sorted(r["stale"]) == sorted(f"{k}:{m}" for k, m in d.FEEDS)


def test_failed_line_push_still_fails_the_run(monkeypatch):
    monkeypatch.setattr(job, "run", lambda **k: {"status": "partial", "stale": [], "failed": 1})
    with pytest.raises(SystemExit):
        job.main([])
