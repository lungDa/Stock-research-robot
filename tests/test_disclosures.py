from app.services.line_cards import visible_text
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


# --- network retry and the self-relaying loop ---------------------------------------------------

def test_load_retries_timeouts_and_5xx_but_not_bad_bodies():
    import requests
    calls, waits = [], []

    def flaky(url, **kw):
        calls.append(kw)
        if len(calls) == 1:
            raise requests.ReadTimeout("slow")
        if len(calls) == 2:
            raise requests.HTTPError(response=type("R", (), {"status_code": 503})())
        return [{"ok": 1}]
    assert d._load("u", fetch=flaky, sleep=waits.append) == [{"ok": 1}]
    assert waits == [3, 10] and calls[0]["socket_timeout"] == (5, 20) and calls[0]["seconds"] == 45

    def always(url, **kw):
        raise requests.ConnectionError("down")
    waits.clear()
    with pytest.raises(requests.ConnectionError):
        d._load("u", fetch=always, sleep=waits.append)
    assert waits == [3, 10]

    def not_found(url, **kw):
        raise requests.HTTPError(response=type("R", (), {"status_code": 404})())
    waits.clear()
    with pytest.raises(requests.HTTPError):
        d._load("u", fetch=not_found, sleep=waits.append)
    with pytest.raises(ValueError):
        d._load("u", fetch=lambda url, **kw: (_ for _ in ()).throw(ValueError("bad json")), sleep=waits.append)
    assert waits == []


def test_next_slot_aligns_to_quarter_hours_plus_seven_minutes():
    assert job.next_slot(0) == 7 * 60
    assert job.next_slot(7 * 60) == 22 * 60
    assert job.next_slot(8 * 60) == 22 * 60
    assert job.next_slot(3600 + 52 * 60 + 1) == 2 * 3600 + 7 * 60


class Clock:
    def __init__(self, now=0):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


def fake_lease(held=None, lose_after=None):
    log = {"renews": 0, "released": False}

    def acquire(key, seconds):
        return None if held else "me"

    def renew(key, owner, seconds):
        log["renews"] += 1
        return lose_after is None or log["renews"] <= lose_after

    def release(key, owner):
        log["released"] = True
    return (acquire, renew, release), log


def fresh_state(clock):
    return lambda kind, market: {"last_success_at": clock()}


def test_loop_polls_every_slot_then_relays_once():
    clock = Clock(7 * 60)
    lease, log = fake_lease()
    passes, sent = [], []
    out = job.loop(seconds=3600, relay=True, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: passes.append(clock()) or {"status": "finished"},
                   send=lambda wf, env: sent.append(wf), maintenance=lambda: False, lease=lease,
                   state=fresh_state(clock))
    assert passes == [420, 1320, 2220, 3120]  # :07 :22 :37 :52, the next slot is past the deadline
    assert sent == ["disclosures.yml"] and log["released"] and out["status"] == "done"
    assert out["relayed"] and not out.get("failed") and out["stale"] == []


def test_loop_exits_when_another_loop_holds_the_lease():
    lease, log = fake_lease(held=True)
    out = job.loop(seconds=3600, relay=True, env={}, once=lambda: pytest.fail("must not poll"),
                   send=lambda *a: pytest.fail("must not relay"), maintenance=lambda: False, lease=lease)
    assert out == {"status": "loop_running"} and not log["released"]


def test_loop_stops_on_maintenance_or_lost_lease():
    clock = Clock(0)
    lease, _ = fake_lease()
    out = job.loop(seconds=3600, relay=True, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: pytest.fail("must not poll"), send=lambda *a: pytest.fail("no relay"),
                   maintenance=lambda: True, lease=lease, state=fresh_state(clock))
    assert out["status"] == "maintenance" and out["passes"] == 0 and not out.get("failed")
    lease, log = fake_lease(lose_after=1)
    sent = []
    out = job.loop(seconds=3600, relay=True, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "finished"}, send=lambda *a: sent.append(a),
                   maintenance=lambda: False, lease=lease, state=fresh_state(clock))
    # Still hands over: if nobody holds the lease the chain goes on; if someone does, the new run exits.
    assert out["status"] == "lease_lost" and out["passes"] == 1 and log["released"] and len(sent) == 1


def test_loop_survives_failing_passes_but_flags_stale_feeds_and_failed_relay():
    clock = Clock(4 * 3600 + 7 * 60)
    lease, _ = fake_lease()

    def boom():
        raise RuntimeError("db down")
    out = job.loop(seconds=1800, relay=True, env={}, clock=clock, sleep=clock.sleep, once=boom,
                   send=lambda *a: (_ for _ in ()).throw(RuntimeError("http_500")),
                   maintenance=lambda: False, lease=lease, state=lambda kind, market: {"last_success_at": 0})
    assert out["passes"] == 2 and out["partial_passes"] == 2 and not out["relayed"]
    assert out["failed"] and len(out["stale"]) == 4


def test_loop_without_relay_on_branches_and_zero_minutes_is_one_pass():
    clock = Clock(100)
    lease, _ = fake_lease()
    passes = []
    out = job.loop(seconds=0, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: passes.append(1) or {"status": "partial"},
                   send=lambda *a: pytest.fail("no relay"), maintenance=lambda: False, lease=lease,
                   state=fresh_state(clock))
    assert passes == [1] and out["partial_passes"] == 1 and not out["relayed"] and not out.get("failed")


def test_gift_to_several_transferees_is_several_stable_events():
    gift = {**INSIDER_TW, "預定轉讓方式及股數-轉讓方式": "贈與", "預定轉讓方式及股數-轉讓股數": "",
            "預定轉讓總股數-自有持股": "150000", "受讓人": "甲", "目前持有股數-自有持股": "10572254"}
    other = {**gift, "受讓人": "乙", "目前持有股數-自有持股": "10422254"}
    a, b = d.parse_insider(gift, "TW"), d.parse_insider(other, "TW")
    assert a["event_key"] != b["event_key"]
    # Rows without a transferee keep the key they were stored under before.
    plain = d.parse_insider(INSIDER_TW, "TW")
    assert plain["event_key"] == d._hash("insider", "TW", "3535", plain["published"], "董事本人",
                                         "由田新技股份有限公司", "一般交易(每日得轉讓股數限制)", "3000000",
                                         plain["period"])
    assert len(d.ingest([a, b])) == 2
    assert d.ingest([a, b]) == [] and d.ingest([a, b]) == []
    # A same-key duplicate inside one answer no longer flips the stored revision run after run.
    twin = {**a, "revision": "other"}
    first = d.ingest([a, twin])
    assert d.ingest([a, twin]) == [] and len(first) <= 1


def test_loop_rides_out_a_database_blip_while_waiting():
    clock = Clock(7 * 60)
    calls = {"n": 0}

    def renew(key, owner, seconds):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return True
    passes = []
    out = job.loop(seconds=1800, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: passes.append(1) or {"status": "finished"}, maintenance=lambda: False,
                   lease=(lambda k, s: "me", renew, lambda k, o: (_ for _ in ()).throw(RuntimeError("down"))),
                   state=fresh_state(clock))
    assert len(passes) == 2 and out["status"] == "done"


def test_load_does_not_retry_bad_urls_or_client_errors():
    import requests
    waits = []
    with pytest.raises(requests.exceptions.InvalidURL):
        d._load("u", fetch=lambda url, **kw: (_ for _ in ()).throw(requests.exceptions.InvalidURL("x")),
                sleep=waits.append)
    calls = []

    def limited(url, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise requests.HTTPError(response=type("R", (), {"status_code": 429})())
        raise requests.exceptions.ChunkedEncodingError("cut")
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        d._load("u", fetch=limited, sleep=waits.append)
    assert waits == [3, 10] and len(calls) == 3


def test_handoff_run_waits_for_a_lease_the_old_run_could_not_release():
    clock = Clock(7 * 60)
    tries = {"n": 0}

    def acquire(key, seconds):
        tries["n"] += 1
        return "me" if tries["n"] >= 4 else None
    lease = (acquire, lambda k, o, s: True, lambda k, o: None)
    out = job.loop(seconds=1800, relay=False, handoff=True, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "finished"}, maintenance=lambda: False, lease=lease,
                   state=fresh_state(clock))
    assert tries["n"] == 4 and out["status"] == "done"
    # A plain scheduled run does not wait.
    tries["n"] = -100
    out = job.loop(seconds=1800, relay=False, handoff=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: pytest.fail("no poll"), maintenance=lambda: False, lease=lease)
    assert out == {"status": "loop_running"} and tries["n"] == -99
    # A hand-over run gives up after HANDOFF_WAIT.
    clock2 = Clock(0)
    out = job.loop(seconds=1800, relay=False, handoff=True, env={}, clock=clock2, sleep=clock2.sleep,
                   once=lambda: pytest.fail("no poll"), maintenance=lambda: False,
                   lease=(lambda k, s: None, None, None))
    assert out == {"status": "loop_running"} and job.HANDOFF_WAIT <= clock2() <= job.HANDOFF_WAIT + 60


def test_release_is_retried_and_reported():
    clock = Clock(7 * 60)
    calls = {"n": 0}

    def release(key, owner):
        calls["n"] += 1
        raise RuntimeError("db down")
    out = job.loop(seconds=0, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "finished"}, maintenance=lambda: False,
                   lease=(lambda k, s: "me", lambda k, o, s: True, release), state=fresh_state(clock))
    assert calls["n"] == 3 and out["released"] is False


def test_an_hour_of_crashes_or_failed_line_sends_fails_the_run():
    clock = Clock(7 * 60)
    lease, _ = fake_lease()
    out = job.loop(seconds=3600, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "partial", "failed": 2}, maintenance=lambda: False, lease=lease,
                   state=fresh_state(clock))
    assert out["worst_bad_streak"] == 4 and out["failed"]
    seq = iter([{"status": "error"}] * 3 + [{"status": "finished"}])
    out = job.loop(seconds=3600, relay=False, env={}, clock=clock, sleep=clock.sleep, once=lambda: next(seq),
                   maintenance=lambda: False, lease=fake_lease()[0], state=fresh_state(clock))
    assert out["worst_bad_streak"] == 3 and not out.get("failed")


def test_a_feed_stale_in_the_middle_still_fails_the_run():
    clock = Clock(7 * 60)
    states = iter([0, 0] + [None] * 10)

    def state(kind, market):
        v = next(states, None)
        return {"last_success_at": v if v is not None else clock()}
    clock.now = 4 * 3600 + 7 * 60
    out = job.loop(seconds=1800, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "finished"}, maintenance=lambda: False, lease=fake_lease()[0],
                   state=state)
    assert out["stale"] == ["material:TW", "material:TWO"] and out["failed"]


def test_unconfirmed_lease_stops_before_it_could_have_lapsed():
    clock = Clock(7 * 60)

    def renew(key, owner, seconds):
        raise RuntimeError("db down")
    passes = []
    out = job.loop(seconds=5 * 3600, relay=False, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: passes.append(1) or {"status": "finished"}, maintenance=lambda: False,
                   lease=(lambda k, s: "me", renew, lambda k, o: None), state=fresh_state(clock))
    assert out["status"] == "lease_lost" and len(passes) <= 2


def test_relay_failure_reports_only_the_http_status():
    clock = Clock(7 * 60)
    out = job.loop(seconds=0, relay=True, env={}, clock=clock, sleep=clock.sleep,
                   once=lambda: {"status": "finished"}, maintenance=lambda: False, lease=fake_lease()[0],
                   send=lambda *a: (_ for _ in ()).throw(job.DispatchError(403)), state=fresh_state(clock))
    assert out["relay_error"] == "http_403" and out["failed"]


def test_main_uses_a_separate_lease_and_no_relay_off_main(monkeypatch):
    seen = {}
    monkeypatch.setattr(job, "loop", lambda **kw: seen.update(kw) or {"status": "done"})
    monkeypatch.setenv("GITHUB_REF", "refs/heads/claude/x")
    monkeypatch.setenv("HANDOFF", "true")
    monkeypatch.setenv("LOOP_MINUTES", "999")
    job.main(["x", "--loop"])
    assert seen == {"seconds": job.LOOP_SECONDS, "relay": False, "key": job.TEST_LOOP_KEY, "handoff": False}
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("LOOP_MINUTES", "20")
    job.main(["x", "--loop"])
    assert seen == {"seconds": 1200, "relay": True, "key": job.LOOP_KEY, "handoff": True}
    monkeypatch.setenv("LOOP_MINUTES", "-1")
    with pytest.raises(SystemExit):
        job.main(["x", "--loop"])


def test_gift_events_already_sent_under_the_old_key_are_not_sent_again():
    gift = {**INSIDER_TW, "預定轉讓方式及股數-轉讓方式": "贈與", "預定轉讓方式及股數-轉讓股數": "",
            "預定轉讓總股數-自有持股": "150000", "受讓人": "丙", "目前持有股數-自有持股": "10572254"}
    e = d.parse_insider(gift, "TW")
    old = {**e, "event_key": e["legacy_key"]}
    old.pop("legacy_key")
    assert len(d.ingest([old], {"Ualice": {"3535.TW"}})) == 1
    assert d.ingest([e], {"Ualice": {"3535.TW"}}) == []
    with d.Session() as s:
        rows = s.scalars(d.select(d.DisclosureDelivery).where(d.DisclosureDelivery.user == "Ualice")).all()
        assert len(rows) == 1


def test_same_key_duplicates_keep_one_whatever_the_order():
    e = d.parse_insider(INSIDER_TW, "TW")
    twin = {**e, "revision": "zzz"}
    assert len(d.ingest([e, twin])) == 1
    assert d.ingest([twin, e]) == [] and d.ingest([e, twin]) == []


def test_a_new_transferee_of_an_old_filing_is_still_sent():
    gift = {**INSIDER_TW, "預定轉讓方式及股數-轉讓方式": "贈與", "預定轉讓方式及股數-轉讓股數": "",
            "預定轉讓總股數-自有持股": "150000", "受讓人": "丁", "目前持有股數-自有持股": "10572254"}
    a = d.parse_insider(gift, "TW")
    old = {**a, "event_key": a["legacy_key"]}
    old.pop("legacy_key")
    d.ingest([old], {"Ualice": {"3535.TW"}})
    b = d.parse_insider({**gift, "受讓人": "戊"}, "TW")
    assert len(d.ingest([a, b], {"Ualice": {"3535.TW"}})) == 1 and d.ingest([a, b]) == []


def test_worker_that_lost_its_lease_sends_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(job, "recipients", lambda: {"Ualice": {"6488.TWO"}})
    monkeypatch.setattr(job, "renew_lease", lambda *a: False)
    with pytest.raises(job.LeaseLost):
        job.run(loader=lambda url: pytest.fail("no fetch"), push=lambda *a: sent.append(a), quota=lambda: 200)
    assert sent == []
    from app.db import acquire_lease
    assert acquire_lease(job.WORKER_KEY, 5)  # Released on the way out.


def test_worker_rechecks_its_lease_after_fetch_and_before_each_page(monkeypatch):
    feeds = {d.FEEDS[k]: [] for k in d.FEEDS}
    monkeypatch.setattr(job, "recipients", lambda: {})
    calls = {"n": 0}
    real = job.renew_lease

    def renew(*a):
        calls["n"] += 1
        return real(*a)
    monkeypatch.setattr(job, "renew_lease", renew)
    job.run(loader=lambda url: feeds[url], push=lambda *a: None, quota=lambda: 200)
    assert calls["n"] == 4 * 2 + 1  # before and after each fetch, then before sending


def test_send_pending_stops_before_a_page_when_told():
    e = d.parse_material(MATERIAL_TWO, "TWO")
    d.ingest([e], {"Ualice": {"6488.TWO"}})
    sent = []

    def stop():
        raise job.LeaseLost()
    with pytest.raises(job.LeaseLost):
        d.send_pending(lambda *a: sent.append(a), 100, before_page=stop)
    assert sent == []
    out = d.send_pending(lambda *a: sent.append(a) or True, 100)
    assert out["sent"] == 1


def test_corrected_numbers_on_an_old_gift_filing_are_sent():
    gift = {**INSIDER_TW, "預定轉讓方式及股數-轉讓方式": "贈與", "預定轉讓方式及股數-轉讓股數": "",
            "預定轉讓總股數-自有持股": "150000", "受讓人": "己", "目前持有股數-自有持股": "10572254"}
    a = d.parse_insider(gift, "TW")
    old = {**a, "event_key": a["legacy_key"]}
    old.pop("legacy_key")
    d.ingest([old], {"Ualice": {"3535.TW"}})
    fixed = d.parse_insider({**gift, "目前持有股數-自有持股": "10572000"}, "TW")
    assert len(d.ingest([fixed], {"Ualice": {"3535.TW"}})) == 1


def test_job_records_health_per_feed(monkeypatch):
    import requests
    monkeypatch.setattr(job, "recipients", lambda: {})

    def loader(url):
        if url == d.FEEDS[("insider", "TWO")]:
            raise requests.ReadTimeout("slow")
        return [TPEX_EMPTY] if "TWO" in url or "_O" in url else []
    job.run(loader=loader, push=lambda *a: True, quota=lambda: 200)
    from app.db import get
    assert get("source_health:disclosures:insider:TWO")["last_error"] == "ReadTimeout"
    assert get("source_health:disclosures:material:TW")["consecutive_failures"] == 0
