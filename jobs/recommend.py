"""交易日11:30/19:30排名，固定outbox及retry key防重送。"""
import argparse,json,time,uuid
from requests.exceptions import ConnectionError, HTTPError, RequestException, Timeout
from app.db import init_db,get,put,leased
from app.services.freshness import local_now,TAIPEI
from app.services.accounts import member_users,can_use_personal
from app.services.market_recommendations import preferences,is_session,target_day,collect,rank,messages
from app.services.multifactor import settings_for
from app.channels.line import LineQuotaError,quota,push,push_message,push_messages
from app.config import settings
from app.services import line_cards
from app.services.ranking_diagnostics import (
    RANKING_COUNT_FIELDS, RANKING_FAILURE_REASONS, RANKING_STATUSES, retain_github_completed, retain_github_latest,
    retain_top10_acceptance,
)



class RankingBlocked(RuntimeError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _line_push_failure(exc):
    if isinstance(exc, (Timeout, ConnectionError)):
        return 'line_push_transport_uncertain'
    if isinstance(exc, HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code == 429:
            return 'line_push_rate_or_quota_limited'
        if code in (401, 403):
            return 'line_push_auth_rejected'
        if code == 409:
            return 'line_push_conflict_unconfirmed'
        if 500 <= code < 600:
            return 'line_push_server_uncertain'
        if 400 <= code < 500:
            return 'line_push_request_rejected'
    return 'line_push_failed'


def _line_request(reason, call, *args):
    try:
        return call(*args)
    except LineQuotaError as exc:
        raise RankingBlocked(exc.reason, "LINE quota could not be verified") from exc
    except (RequestException, RuntimeError) as exc:
        if reason == 'line_push_failed':
            reason = _line_push_failure(exc)
        raise RankingBlocked(reason, "LINE request did not complete") from exc


def _delivery_result(dry_run, reports, four_reports, initial_remaining, after_four, remaining,
                     *, four_build_failed=0, four_mode_rows=None, four_inputs=None):
    return {
        'four_mode_rows': four_mode_rows or {},
        'four_inputs': four_inputs or {},
        'status': 'preview' if dry_run else ('partial' if four_build_failed else 'sent'),
        'reports': reports,
        'four_reports': four_reports,
        'four_build_failed': four_build_failed,
        'messages_sent': initial_remaining - remaining,
        'top10_messages_accepted': after_four - remaining,
        'four_rank_messages_accepted': initial_remaining - after_four,
    }


def _merge_counts(total, part):
    """Add nested integer counts from part into total."""
    for key, value in part.items():
        if isinstance(value, dict):
            _merge_counts(total.setdefault(key, {}), value)
        elif type(value) is int:
            total[key] = total.get(key, 0) + value


def _emit_attempt(record, diagnostics):
    if diagnostics is not None:
        diagnostics.update(record)
    print(json.dumps({'event': 'ranking_delivery_attempt', **record}, sort_keys=True), flush=True)


def run_with_diagnostics(slot, *, source, dry_run=True, now=None, catch_up=False, diagnostics=None):
    """Run the same worker once and log only allowlisted delivery metadata."""
    if source not in ('github', 'http_scheduler') or slot not in ('morning', 'evening'):
        raise ValueError("invalid ranking diagnostic scope")
    started = (now or local_now()).astimezone(TAIPEI)
    record = {'source': source, 'slot': slot, 'date': str(started.date()),
              'mode': 'preview' if dry_run else 'send'}
    accepted = 0

    def observe_top10_acceptance():
        nonlocal accepted
        accepted += 1

    try:
        result = run(slot, dry_run=dry_run, now=started, catch_up=catch_up,
                     observe_top10_acceptance=observe_top10_acceptance)
    except Exception as exc:
        code = exc.reason if isinstance(exc, RankingBlocked) else None
        reason = code if isinstance(code, str) and code in RANKING_FAILURE_REASONS else (
            'time_budget_exceeded' if isinstance(exc, TimeoutError) else 'unexpected_failure'
        )
        record.update(outcome='failed', reason=reason)
        if accepted and not dry_run:
            record['top10_messages_accepted'] = accepted
        _emit_attempt(record, diagnostics)
        if 'top10_messages_accepted' in record:
            retain_top10_acceptance(record, source=source, slot=slot, day=record['date'])
        raise
    outcome = result.get('status')
    if not isinstance(outcome, str) or outcome not in RANKING_STATUSES:
        outcome = 'unknown'
    for name in RANKING_COUNT_FIELDS:
        value = result.get(name)
        if type(value) is int and value >= 0:
            record[name] = value
    if outcome in ('sent', 'partial'):
        outcome = ('top10_api_accepted' if record.get('top10_messages_accepted', 0)
                   else 'no_top10_message_accepted')
    _emit_attempt({**record, 'outcome': outcome}, diagnostics)
    return result


def _in_send_window(now, slot, catch_up):
    start = 11 * 60 + 30 if slot == 'morning' else 19 * 60 + 30
    end = 24 * 60 if catch_up else start + 60
    return start <= now.hour * 60 + now.minute < end


def deliver(user,key,texts,dry_run,remaining,*,before_send=None,on_accept=None):
    if dry_run:return remaining
    state=get(key)
    if state is None:
        if before_send is not None:
            before_send()
        if remaining<len(texts)+5:raise RankingBlocked('line_quota_insufficient','LINE配額不足，排名報告未發送')
        state={'created_at':time.time(),'messages':[{'text':t,'retry_key':str(uuid.uuid4()),'sent':False} for t in texts]};put(key,state)
    if time.time()-state['created_at']>23*3600:raise RankingBlocked('outbox_expired','排名送出狀態逾期，停止重送')
    for entry in state['messages']:
        if entry['sent']:continue
        if before_send is not None:
            before_send()
        if remaining<=5:raise RankingBlocked('line_quota_insufficient','LINE配額不足，保留未確認訊息')
        # Each entry is exactly one push request; a list is several message
        # objects sent together under the entry's single retry key.
        if isinstance(entry['text'],list):
            receipt=_line_request('line_push_failed',push_messages,user,entry['text'],entry['retry_key'])
        elif isinstance(entry['text'],dict):
            receipt=_line_request('line_push_failed',push_message,user,entry['text'],entry['retry_key'])
        else:
            receipt=_line_request('line_push_failed',push,user,entry['text'],entry['retry_key'])
        if isinstance(receipt,dict):
            entry['acceptance']=receipt
            if on_accept is not None and receipt.get('delivery_status') == 'api_accepted_only':
                on_accept()
        entry['sent']=True;remaining-=1;put(key,state)
    return remaining

def ranking_payload(report,app_url):
    """One push: the summary text plus one card per ranked stock."""
    texts=messages(report)
    if not report['items']:
        return texts[0]
    alt=f"股海燈塔｜個人排名 {report['slot_label']}｜{len(report['items'])} 檔"
    return line_cards.single_push(
        lambda:[line_cards.text_message(texts[0]),*line_cards.flex(line_cards.ranking_cards(report,app_url),alt)],
        '\n\n'.join(texts),'top10')

def four_payload(report,summary):
    """One push: one card per research mode; empty modes say 資料不足 or 待接分鐘行情."""
    from app.day_trader.ranking import LABELS
    text=summary(report)
    if not text:return None
    def build():
        header=['股海燈塔｜四模式研究排名','行情日 '+str(report['as_of'])]
        if report.get('scope')=='personal_watchlist':header.append('僅個人追蹤清單，非全市場。')
        elif report.get('scope_label'):header.append(str(report['scope_label']))
        return [line_cards.text_message('\n'.join(header)),
                *line_cards.flex(line_cards.four_mode_cards(report,LABELS),'股海燈塔｜四模式研究排名')]
    return line_cards.single_push(build,text,'four_modes')

def ranking_snapshots(target):
    """Keep same-date market evidence across partial responses."""
    from app.providers.taiwan_official import snapshot, dated_tw_snapshot
    from app.services.market_coverage import date_rows, merge_date_snapshot
    snapshots={}
    for market in ('TW','TWO'):
        key='recommendations:prices:'+market+':'+str(target)
        quotes=get(key,{})
        # In-memory diagnostics for missing-price reasons (not persisted):
        # codes listed without a close on the target date, and 4-digit codes
        # the official file listed only under another date.
        diagnostics={'no_close':sorted(code for code,day in ((quotes.get('_meta') or {}).get('no_close') or {}).items() if day==str(target)),
                     'other_dates':{},'snapshot_error':None}
        try:
            latest=snapshot(market,background=True)
            for code,day in ((latest.get('_meta') or {}).get('no_close') or {}).items():
                if day==str(target) and code not in diagnostics['no_close']:diagnostics['no_close'].append(code)
            diagnostics['other_dates']={code:row['date'] for code,row in latest.items()
                                        if code!='_meta' and isinstance(row,dict) and len(str(code))==4
                                        and row.get('date') and row.get('date')!=str(target)}
            days={v['date'] for k,v in latest.items() if k!='_meta' and isinstance(v,dict) and 'date' in v}
            for day in days:
                saved_key='recommendations:prices:'+market+':'+day
                incoming={**date_rows(latest,day),'_meta':dict(latest.get('_meta',{}))}
                if len(days)!=1:incoming['_meta']['complete']=False
                previous=quotes if day==str(target) else get(saved_key,{})
                merged=merge_date_snapshot(previous,incoming,day)
                if merged:put(saved_key,merged)
                if day==str(target):quotes=merged
        except Exception as exc:
            diagnostics['snapshot_error']=type(exc).__name__
            print({'stage':'ranking_snapshot','market':market,'error_type':type(exc).__name__},flush=True)
        if market=='TW' and (not date_rows(quotes,target) or quotes.get('_meta',{}).get('complete') is not True):
            try:
                backup=dated_tw_snapshot(target)
                # Preserve the primary close for overlapping rows; the dated
                # report supplements gaps without overriding fresh primary data.
                # Keep the primary's no-close list: the dated report has none.
                no_close=(quotes.get('_meta') or {}).get('no_close')
                source={**date_rows(backup,target),**date_rows(quotes,target),
                        '_meta':{**backup.get('_meta',{}),'complete':False,**({'no_close':no_close} if no_close else {})}}
                quotes=merge_date_snapshot(quotes,source,target)
                if quotes:put(key,quotes)
            except Exception as exc:
                print({'stage':'ranking_dated_backup','market':market,'error_type':type(exc).__name__},flush=True)
        rows=date_rows(quotes,target)
        snapshots[market]={**rows,'_meta':{**(quotes.get('_meta') or {}),'diagnostics':diagnostics}} if rows else {'_meta':{'complete':False,'diagnostics':diagnostics}}
    return snapshots


def run(slot,dry_run=True,now=None,catch_up=False,*,observe_top10_acceptance=None):
    now=(now or local_now()).astimezone(TAIPEI);today=now.date()
    if slot not in ('morning','evening'):raise ValueError('slot錯誤')
    if not dry_run and not _in_send_window(now, slot, catch_up):
        return {'status': 'outside_send_window', 'date': str(today), 'slot': slot}

    def require_current_window():
        current = local_now().astimezone(TAIPEI)
        if current.date() != today or not _in_send_window(current, slot, catch_up):
            raise RankingBlocked('send_window_expired', '排名報告已超過原發送時段')

    def deliver_ranking(user, key, texts, preview, remaining, *, top10=False):
        return deliver(user, key, texts, preview, remaining, before_send=require_current_window,
                       on_accept=observe_top10_acceptance if top10 else None)
    init_db()
    if not is_session(today):return {'status':'closed','date':str(today)}
    with leased('recommendations:worker',seconds=840) as acquired:
        if not acquired:raise RankingBlocked('worker_busy','另一排名工作執行中')
        deadline=time.monotonic()+600
        from app.day_trader.reporting import preferences as four_preferences, refresh_cached, summary as four_summary
        members=[u for u in member_users() if can_use_personal(u)]
        users=[u for u in members if preferences(u)['enabled']]
        four_users=[u for u in members if four_preferences(u).get('enabled')]
        if not users and not four_users:return {'status':'no_subscribers'}
        if not dry_run:
            def completed(prefix, user):
                state = get(f'{prefix}:outbox:{today}:{slot}:{user}') or {}
                return bool(state.get('messages')) and all(m.get('sent') for m in state['messages'])
            users = [u for u in users if not completed('recommendations', u)]
            four_users = [u for u in four_users if not completed('four_rankings', u)]
            if not users and not four_users:return {'status':'already_sent','date':str(today),'slot':slot}
        target=target_day(today,slot)
        remaining=0 if dry_run else _line_request('line_quota_unavailable',quota)
        initial_remaining=remaining
        four_reports=four_build_failed=0
        four_mode_rows={}  # rows per mode across users; counts only, no symbols
        four_inputs={}  # why rows were left out, as counts of fixed phrases
        snapshots=None
        if any(dry_run or not get(f'four_rankings:outbox:{today}:{slot}:{u}') for u in four_users):
            # Same target-day market rows as Top 10, so watchlist stocks whose
            # cached quote already moved to another session still rank.
            snapshots=ranking_snapshots(target)
        four_inputs['snapshot_seconds']=int(time.monotonic()-(deadline-600))
        four_started=time.monotonic()
        for user in four_users:
            if time.monotonic()>deadline:raise TimeoutError('排名工作超過時間預算')
            four_key=f'four_rankings:outbox:{today}:{slot}:{user}'
            if get(four_key) and not dry_run:
                remaining=deliver_ranking(user,four_key,[],False,remaining)
                continue
            try:
                four_report=refresh_cached(user,str(target),snapshots=snapshots,deadline=deadline)
                from app.day_trader.ranking import LABELS as FOUR_LABELS
                for mode in FOUR_LABELS:
                    rows=(four_report.get('rankings') or {}).get(mode)
                    four_mode_rows[mode]=four_mode_rows.get(mode,0)+(len(rows) if isinstance(rows,list) else 0)
                _merge_counts(four_inputs,{'symbols_checked':four_report.get('symbols_checked') or 0,
                                           'skipped':four_report.get('skipped') or {},
                                           'missing_reasons':four_report.get('missing_reasons') or {}})
                four_text=four_payload(four_report,four_summary) if any(four_report['rankings'].values()) else None
            except Exception:
                # This report is independent. Keep processing Top 10, but do
                # not swallow outbox, quota or LINE delivery failures below.
                four_build_failed+=1
                continue
            if four_text:
                remaining=deliver_ranking(user,four_key,[four_text],dry_run,remaining)
                four_reports+=1
        four_inputs['four_seconds']=int(time.monotonic()-four_started)
        print({'stage':'four_mode_timing','snapshot_seconds':four_inputs['snapshot_seconds'],
               'four_seconds':four_inputs['four_seconds']},flush=True)
        after_four=remaining
        if not users:
            return _delivery_result(dry_run,[],four_reports,initial_remaining,after_four,remaining,
                                    four_build_failed=four_build_failed,four_mode_rows=four_mode_rows,four_inputs=four_inputs)
        if not dry_run:
            pending_users = []
            for user in users:
                key = f'recommendations:outbox:{today}:{slot}:{user}'
                if get(key):
                    remaining = deliver_ranking(user, key, [], False, remaining, top10=True)
                else:
                    pending_users.append(user)
            users = pending_users
            if not users:
                return _delivery_result(False,[],four_reports,initial_remaining,after_four,remaining,
                                        four_build_failed=four_build_failed,four_mode_rows=four_mode_rows,four_inputs=four_inputs)
        from jobs.refresh_universe import build
        from app.providers.universe import load
        build()
        if snapshots is None:snapshots=ranking_snapshots(target)
        missing_markets=[]
        for market,quotes in snapshots.items():
            dates={v['date'] for k,v in quotes.items() if k!='_meta' and isinstance(v,dict) and 'date' in v}
            if str(target) not in dates:
                missing_markets.append(market)
                snapshots[market]={'_meta':{'complete':False,'diagnostics':(quotes.get('_meta') or {}).get('diagnostics',{})}}
        print({'stage':'ranking_market_coverage','target_date':str(target),'missing_markets':missing_markets},flush=True)
        if len(missing_markets)==2:raise RankingBlocked('target_quotes_missing','No target-date market quotes available')
        symbols=sorted(set(s for s in load() if s.endswith(('.TW','.TWO'))))
        partial=bool(missing_markets) or get('universe:scope',{}).get('partial',True) or any(not v.get('_meta',{}).get('complete',True) for v in snapshots.values())
        reports=[]
        for user in users:
            if time.monotonic()>deadline:raise TimeoutError('排名工作超過時間預算')
            key=f'recommendations:outbox:{today}:{slot}:{user}';pending=get(key)
            if pending and not dry_run:
                remaining=deliver_ranking(user,key,[],False,remaining,top10=True);continue
            items,coverage=collect(symbols,snapshots,target,user,deadline)
            # Market-only public stock codes, not a user's holdings or rules.
            # The bounded existing price worker can repair one missing quote
            # per scheduled run without increasing the daily provider cap.
            gaps=coverage.pop('missing_price_symbols',None)
            if gaps is not None:
                put('market:price_gaps:'+str(target),{'at':time.time(),'target_date':str(target),'symbols':gaps})
            report={**rank(items,settings_for(user),today),'coverage':coverage,'target_date':str(target),'date':str(today),'slot':slot,'slot_label':'11:30' if slot=='morning' else '19:30','universe_partial':partial,'missing_markets':missing_markets,'generated_at':now.isoformat()}
            texts=[ranking_payload(report,settings.public_app_url)]
            if not dry_run:
                require_current_window()
            put('recommendations:'+('preview:' if dry_run else 'latest:')+user,report)
            remaining=deliver_ranking(user,key,texts,dry_run,remaining,top10=True)
            reports.append({'matched':report['matched'],'round':report['round'],'coverage':coverage,'messages':len(texts)})
        return _delivery_result(dry_run,reports,four_reports,initial_remaining,after_four,remaining,
                                four_build_failed=four_build_failed,four_mode_rows=four_mode_rows,four_inputs=four_inputs)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--slot', choices=['morning', 'evening', 'auto'], required=True)
    parser.add_argument('--send', action='store_true')
    parser.add_argument('--catch-up', action='store_true',
                        help='one named slot, still sendable until midnight (used by ranking-wake.yml)')
    args = parser.parse_args(argv)
    now = local_now()
    catch_up = args.slot == 'auto' or args.catch_up
    if args.slot == 'auto':
        slots = ['evening', 'morning'] if (now.hour, now.minute) >= (19, 30) else ['morning']
    else:
        slots = [args.slot]
    failed = False
    for slot in slots:
        audit = {}
        try:
            started = (local_now() if catch_up else now).astimezone(TAIPEI)
            result = run_with_diagnostics(slot, source='github', dry_run=not args.send,
                                          now=started, catch_up=catch_up, diagnostics=audit)
            retain_top10_acceptance(audit, source='github', slot=slot, day=started.date().isoformat())
            print(result, flush=True)
            if result.get("four_build_failed"):
                failed = True
        except Exception:
            # The diagnostic marker already contains a safe, categorized outcome.
            failed = True
        finally:
            if audit:
                retain_github_latest(audit, slot=slot, started=started)
                retain_github_completed(audit, slot=slot, started=started)
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
