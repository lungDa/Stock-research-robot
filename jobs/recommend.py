"""交易日11:30/19:30排名，固定outbox及retry key防重送。"""
from functools import partial as partial_call
import argparse,json,time,uuid
from datetime import datetime,time as dt_time
from requests.exceptions import ConnectionError, HTTPError, RequestException, Timeout
from app.db import init_db,get,put,claim,owned_lease,renew_lease,put_many_leased
from app.services.freshness import local_now,TAIPEI
from app.services.accounts import member_users,can_use_personal
from app.services.market_recommendations import preferences,is_session,target_day,collect,rank,messages,COLLECT_READERS
from app.services.multifactor import settings_for
from app.channels.line import LineQuotaError,quota,push,push_message,push_messages
from app.config import settings
from app.services import line_cards
from app.services.ranking_diagnostics import (
    EARLY_LEAD_MINUTES, RANKING_COUNT_FIELDS, RANKING_FAILURE_REASONS, RANKING_STATUSES, retain_github_completed,
    retain_github_latest, retain_top10_acceptance,
)

ARCHIVE_SECONDS = 90  # All research archives together; the job's own result is recorded after them.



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


def run_with_diagnostics(slot, *, source, dry_run=True, now=None, catch_up=False, diagnostics=None, early=False):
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
        result = run(slot, dry_run=dry_run, now=started, catch_up=catch_up, early=early,
                     observe_top10_acceptance=observe_top10_acceptance)
    except Exception as exc:
        code = exc.reason if isinstance(exc, RankingBlocked) else None
        reason = code if isinstance(code, str) and code in RANKING_FAILURE_REASONS else (
            'time_budget_exceeded' if isinstance(exc, TimeoutError) else 'unexpected_failure'
        )
        record.update(outcome='failed', reason=reason)
        if accepted and not dry_run:
            record['top10_messages_accepted'] = accepted
        four = (getattr(exc, 'counts', None) or {}).get('four_rank_messages_accepted')
        if type(four) is int and four > 0 and not dry_run:
            record['four_rank_messages_accepted'] = four  # The other report may have been sent.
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


def _slot_minute(slot):
    return 11 * 60 + 30 if slot == 'morning' else 19 * 60 + 30


def _in_send_window(now, slot, catch_up, early=False):
    """early: the run may start (and build) EARLY_LEAD_MINUTES before the slot; it still
    sends nothing before the slot (see run's hold_for_slot)."""
    start = _slot_minute(slot)
    end = 24 * 60 if catch_up else start + 60
    if early:
        start -= EARLY_LEAD_MINUTES
    return start <= now.hour * 60 + now.minute < end


def deliver(user,key,texts,dry_run,remaining,*,before_send=None,on_accept=None,save_state=None):
    """Send one outbox; every retry of an entry reuses its stored LINE retry key.

    The outbox is created with an atomic insert, so two workers that both find
    no outbox still end up sending the same entries under the same retry keys.
    ``save_state`` writes progress (default put); the ranking worker passes a
    writer that only commits while it still holds its lease."""
    if dry_run:return remaining
    save=save_state or put
    state=get(key)
    if state is None:
        if not texts:return remaining  # Resend-only call and nothing stored: nothing to send.
        if before_send is not None:
            before_send()
        if remaining<len(texts)+5:raise RankingBlocked('line_quota_insufficient','LINE配額不足，排名報告未發送')
        candidate={'created_at':time.time(),'messages':[{'text':t,'retry_key':str(uuid.uuid4()),'sent':False} for t in texts]}
        if claim(key,candidate):
            state=candidate
        else:
            state=get(key)  # Another worker created it first: send its entries, not ours.
            if state is None:raise RankingBlocked('outbox_claim_unresolved','排名送出狀態無法確認，停止發送')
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
        # When LINE accepted it (seconds): jobs/line_delivery_stats measures the on-time rate.
        # A 409 is a retry LINE had already accepted earlier, at a time we do not know.
        if not (isinstance(receipt,dict) and receipt.get('http_status')==409):
            entry.setdefault('accepted_at',time.time())
        else:
            entry.setdefault('accepted_at',None)
        if isinstance(receipt,dict):
            entry['acceptance']=receipt
            if on_accept is not None and receipt.get('delivery_status') == 'api_accepted_only':
                on_accept()
        entry['sent']=True;remaining-=1;save(key,state)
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
    from app.providers.taiwan_official import snapshot, dated_tw_snapshot, dated_tpex_snapshot
    from app.services.market_coverage import date_rows, merge_date_snapshot
    snapshots={}
    for market in ('TW','TWO'):
        key='recommendations:prices:'+market+':'+str(target)
        quotes=get(key,{})
        # In-memory diagnostics for missing-price reasons (not persisted):
        # codes listed without a close on the target date, and 4-digit codes
        # the official file listed only under another date.
        diagnostics={'no_close':[],'other_dates':{},'snapshot_error':None}
        try:
            latest=snapshot(market,background=True,seconds=45)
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
        if not date_rows(quotes,target) or quotes.get('_meta',{}).get('complete') is not True:
            try:
                backup=(dated_tw_snapshot if market=='TW' else dated_tpex_snapshot)(target)
                # Preserve the primary close for overlapping rows; the dated
                # report supplements gaps without overriding fresh primary data.
                # merge_date_snapshot keeps the primary's no-close list.
                # dated_codes: what the dated report itself holds, so early readiness is measured on
                # the report alone, never on rows merged in from a cache or a cut-short primary.
                source={**date_rows(backup,target),**date_rows(quotes,target),
                        '_meta':{**backup.get('_meta',{}),'complete':False,
                                 'dated_codes':sorted(date_rows(backup,target)),
                                 # Listed in the report with no trade that day: answered, no price.
                                 'dated_no_close':sorted(code for code,day in ((backup.get('_meta') or {}).get('no_close') or {}).items()
                                                         if day==str(target))}}
                quotes=merge_date_snapshot(quotes,source,target)
                if quotes:put(key,quotes)
            except Exception as exc:
                print({'stage':'ranking_dated_backup','market':market,'error_type':type(exc).__name__},flush=True)
        rows=date_rows(quotes,target)
        # From the final merged evidence: a complete response that replaced
        # an older no-close list is not overridden by stale entries.
        diagnostics['no_close']=sorted(code for code,day in ((quotes.get('_meta') or {}).get('no_close') or {}).items()
                                       if day==str(target) and code not in rows)
        snapshots[market]={**rows,'_meta':{**(quotes.get('_meta') or {}),'diagnostics':diagnostics}} if rows else {'_meta':{'complete':False,'diagnostics':diagnostics}}
    return snapshots


WORKER_KEY='recommendations:worker'
WORKER_TTL=840      # Renewed at each stage and before every push, so it only bounds crash recovery.
TOP10_BUDGET=480    # Seconds for Top 10 (building and sending).
EARLY_RECHECK_SECONDS=120  # Early run with incomplete market data: look again this often until the slot.
FOUR_BUDGET=240     # Seconds for the four-mode report, counted from when it starts. Both slots of
                    # an auto run stay inside the 27-minute job timeout.
# Errors that stop the whole run: the other report must not keep sending either.
GLOBAL_BLOCKS=frozenset({'worker_lease_lost','send_window_expired','line_quota_unavailable',
                         'line_quota_insufficient','line_quota_no_target_limit','line_quota_invalid_response',
                         'line_quota_token_missing','line_push_auth_rejected','outbox_claim_unresolved'})


# A push whose result is unknown may have used one message of the quota.
UNCERTAIN_PUSH=frozenset({'line_push_transport_uncertain','line_push_server_uncertain',
                          'line_push_conflict_unconfirmed','line_push_failed'})


def _is_global(exc):
    return isinstance(exc,RankingBlocked) and exc.reason in GLOBAL_BLOCKS


class _Worker:
    """The ranking worker's lease: renewed before work, required for every write of send state."""
    def __init__(self,owner):
        self.owner=owner

    def renew(self):
        if not renew_lease(WORKER_KEY,self.owner,WORKER_TTL):
            raise RankingBlocked('worker_lease_lost','排名工作鎖已失效，停止發送')

    def save(self,key,state):
        if not put_many_leased({key:state},WORKER_KEY,self.owner,seconds=WORKER_TTL):
            raise RankingBlocked('worker_lease_lost','排名工作鎖已失效，停止發送')


def run(slot,dry_run=True,now=None,catch_up=False,*,observe_top10_acceptance=None,early=False,sleep=time.sleep):
    """Top 10 first, then the four-mode report.

    early (with catch_up, from ranking-wake): started up to EARLY_LEAD_MINUTES before the
    slot. Top 10 is built first and held until the slot time, sent then, and only after
    that is four-mode built and sent (a slow four-mode can never delay Top 10). Each has its own time budget and
    its own failures; only GLOBAL_BLOCKS stop both. A Top 10 error is raised
    after the four-mode report ran, a four-mode send error after Top 10 was sent,
    so diagnostics keep the exact reason and later runs resend only what is left."""
    now=(now or local_now()).astimezone(TAIPEI);today=now.date()
    if slot not in ('morning','evening'):raise ValueError('slot錯誤')
    early=bool(early and catch_up and not dry_run)
    if not dry_run and not _in_send_window(now, slot, catch_up, early):
        return {'status': 'outside_send_window', 'date': str(today), 'slot': slot}
    slot_start=datetime.combine(today,dt_time(_slot_minute(slot)//60,_slot_minute(slot)%60),TAIPEI)

    def require_current_window():
        current = local_now().astimezone(TAIPEI)
        if current.date() != today or not _in_send_window(current, slot, catch_up, early):
            raise RankingBlocked('send_window_expired', '排名報告已超過原發送時段')
    init_db()
    if not is_session(today):return {'status':'closed','date':str(today)}
    with owned_lease(WORKER_KEY,seconds=WORKER_TTL) as owner:
        if not owner:raise RankingBlocked('worker_busy','另一排名工作執行中')
        worker=_Worker(owner)
        started=time.monotonic()
        members=[u for u in member_users() if can_use_personal(u)]

        def completed(prefix, user):
            state = get(f'{prefix}:outbox:{today}:{slot}:{user}') or {}
            return bool(state.get('messages')) and all(m.get('sent') for m in state['messages'])

        def subscribers(prefix, enabled):
            """(subscribed, still to send) for one report; its own errors stay its own."""
            wanted=[u for u in members if enabled(u)]
            return wanted,(wanted if dry_run else [u for u in wanted if not completed(prefix,u)])
        errors=[]
        top10_setup_failed=four_setup_failed=0
        try:
            top10_wanted,users=subscribers('recommendations',lambda u:preferences(u)['enabled'])
        except Exception as exc:
            top10_wanted,users,top10_setup_failed=[],[],1
            errors.append(exc)  # Raised after the four-mode report had its turn.
        try:
            from app.day_trader.reporting import preferences as four_preferences
            four_wanted,four_users=subscribers('four_rankings',lambda u:four_preferences(u).get('enabled'))
        except Exception:
            four_wanted,four_users,four_setup_failed=[],[],1  # Top 10 still goes out.
        broken=top10_setup_failed or four_setup_failed
        if not top10_wanted and not four_wanted and not broken:return {'status':'no_subscribers'}
        if not dry_run and not users and not four_users and not broken:
            return {'status':'already_sent','date':str(today),'slot':slot}
        target=target_day(today,slot)
        initial_remaining=0 if dry_run else _line_request('line_quota_unavailable',quota)
        progress={'remaining':initial_remaining,'top10':0,'four':0}
        shared={}

        def market_rows():
            """Target-day market rows, fetched once and never changed by a report."""
            if 'snapshots' not in shared:
                shared['snapshots']=ranking_snapshots(target)
            return {market:dict(rows) for market,rows in shared['snapshots'].items()}

        def send(user,key,texts,kind):
            accepted=[0]

            def on_accept():
                accepted[0]+=1
                if kind=='top10' and observe_top10_acceptance is not None:
                    observe_top10_acceptance()

            def before_send():
                require_current_window()
                worker.renew()
            before=progress['remaining']
            try:
                after=deliver(user,key,texts,dry_run,before,before_send=before_send,on_accept=on_accept,
                              save_state=worker.save)
            except Exception as exc:
                # Count what LINE accepted, plus one push only when its result is unknown.
                progress[kind]+=accepted[0]
                unsure=isinstance(exc,RankingBlocked) and exc.reason in UNCERTAIN_PUSH
                progress['remaining']=before-accepted[0]-(1 if unsure else 0)
                if _is_global(exc):
                    raise
                # One person's failed send must not keep the others from theirs: keep the
                # error, raise it once all the work this run can do is done.
                errors.append(exc)
                return
            progress[kind]+=before-after if not dry_run else 0
            progress['remaining']=after

        held=[]  # Early run: pushes built before the slot wait here, in build order.
        early_stats={'held':0}

        def still_wanted(user,kind):
            """Re-checked after the wait: a member who turned the report off meanwhile gets nothing."""
            if not can_use_personal(user):
                return False
            if kind=='top10':
                return bool(preferences(user)['enabled'])
            from app.day_trader.reporting import preferences as four_preferences
            return bool(four_preferences(user).get('enabled'))

        def send_checked(user,key,texts,kind):
            # Early runs build long before they send: check the member still wants it.
            if not early or still_wanted(user,kind):
                send(user,key,texts,kind)

        def flush_held():
            while held:
                try:
                    send_checked(*held.pop(0))
                except Exception as exc:
                    if _is_global(exc):
                        raise
                    errors.append(exc)  # One member's failed re-check never holds up the rest.

        def send_or_hold(user,key,texts,kind):
            if early and local_now().astimezone(TAIPEI)<slot_start:
                held.append((user,key,texts,kind))
                early_stats['held']+=1
                return
            flush_held()  # Never let a later push overtake one already built (Top 10 first).
            send_checked(user,key,texts,kind)

        def hold_for_slot():
            """One lease renewal, then a plain sleep: nothing touches the database while waiting.
            EARLY_LEAD_MINUTES stays below WORKER_TTL (tested), and before_send renews again."""
            worker.renew()
            while True:
                left=(slot_start-local_now().astimezone(TAIPEI)).total_seconds()
                if left<=0:
                    return
                if left>WORKER_TTL-120:  # Only if the lead were ever raised past the lease.
                    sleep(WORKER_TTL-120)
                    worker.renew()
                    continue
                sleep(left)

        def global_counts(exc):
            exc.counts={'top10_messages_accepted':progress['top10'],
                        'four_rank_messages_accepted':progress['four']}
            return exc

        top10_out={'reports':[]}
        four_out={'reports':0,'build_failed':four_setup_failed,'rows':{},'inputs':{}}
        if early and local_now().astimezone(TAIPEI)<slot_start:
            fetch_errors=0
            universe=_early_universe()
            coverage={}
            try:
                coverage.clear()
                complete=_snapshots_complete(market_rows(),target,universe,coverage)
            except Exception:
                # A failed look proves nothing: keep looking until the slot, then build from
                # whatever is there (the reports fetch again with their own error handling).
                complete=False
                fetch_errors+=1
                shared.clear()
            checks=1
            while not complete and local_now().astimezone(TAIPEI)<slot_start:
                # Evening data may still be arriving: look again every EARLY_RECHECK_SECONDS and
                # build as soon as both markets are in (pushes still wait for the slot). Each look
                # is one bounded fetch; a run that is still short at the slot builds from what
                # is there then, as before.
                left=(slot_start-local_now().astimezone(TAIPEI)).total_seconds()
                if not dry_run:
                    worker.renew()
                sleep(max(1,min(EARLY_RECHECK_SECONDS,left)))
                shared.clear()
                if local_now().astimezone(TAIPEI)>=slot_start:
                    break
                checks+=1
                try:
                    coverage.clear()
                    complete=_snapshots_complete(market_rows(),target,universe,coverage)
                except Exception:
                    complete=False
                    fetch_errors+=1
                    shared.clear()
            if not complete:
                hold_for_slot()
                shared.clear()
                print({'stage':'ranking_early','skipped':'incomplete_market_data','checks':checks,
                       'fetch_errors':fetch_errors,'dated_coverage':coverage,
                       'universe':universe is not None},flush=True)
            elif checks>1 or coverage:
                print({'stage':'ranking_early','ready_after_checks':checks,'fetch_errors':fetch_errors,
                       'dated_coverage':coverage},flush=True)
        stage_seconds={}   # Build time per report, held pushes excluded: the Top 10 read speed.
        for stage,budget,work in (('top10',TOP10_BUDGET,lambda deadline:_run_top10(
                                        users,today,slot,target,now,dry_run,deadline,market_rows,send_or_hold,
                                        require_current_window,top10_out)),
                                  ('four',FOUR_BUDGET,lambda deadline:_run_four(
                                        four_users,today,slot,target,dry_run,deadline,market_rows,send_or_hold,
                                        four_out))):
            if not dry_run:
                worker.renew()
            if stage=='four' and held:
                # Four-mode's budget is checked per member, not a hard stop, so it could run past
                # the slot: always send Top 10 on time first, then build four-mode.
                try:
                    hold_for_slot()
                    flush_held()
                except Exception as exc:
                    if _is_global(exc):
                        raise global_counts(exc)
                    errors.append(exc)
            stage_started=time.monotonic()
            try:
                work(time.monotonic()+budget)
            except Exception as exc:
                if _is_global(exc):
                    raise global_counts(exc)
                errors.append(exc)
            finally:
                stage_seconds[stage]=int(time.monotonic()-stage_started)
        if held:
            try:
                hold_for_slot()
                flush_held()  # Built order: Top 10 first, then four-mode.
            except Exception as exc:
                if _is_global(exc):
                    raise global_counts(exc)
                errors.append(exc)
        if early_stats['held']:
            print({'stage':'ranking_early','held_pushes':early_stats['held']},flush=True)
        four_inputs=four_out['inputs']
        print({'stage':'ranking_timing','total_seconds':int(time.monotonic()-started),
               'snapshot_seconds':four_inputs.get('snapshot_seconds',0),
               'four_seconds':four_inputs.get('four_seconds',0),
               'top10_seconds':stage_seconds.get('top10'),'top10_symbols':top10_out.get('symbols'),
               'collect_readers':COLLECT_READERS},flush=True)
        archive_until=time.monotonic()+ARCHIVE_SECONDS
        for name,write in [*top10_out.get('archive',[]),*four_out.get('archive',[])]:
            began=time.monotonic()
            if began>archive_until:
                print({'stage':'research_archive','kind':name,'state':'skipped_time'},flush=True)
                continue
            print({'stage':'research_archive','kind':name,'state':write(),'seconds':round(time.monotonic()-began,1)},flush=True)
        if errors:
            exc=errors[0]  # Top 10's error first; otherwise the four-mode one.
            exc.counts={'top10_messages_accepted':progress['top10'],'four_rank_messages_accepted':progress['four']}
            raise exc
        return {
            'four_mode_rows': four_out['rows'],
            'four_inputs': four_inputs,
            'status': 'preview' if dry_run else ('partial' if four_out['build_failed'] else 'sent'),
            'reports': top10_out['reports'],
            'four_reports': four_out['reports'],
            'four_build_failed': four_out['build_failed'],
            'messages_sent': initial_remaining-progress['remaining'],
            'top10_messages_accepted': progress['top10'],
            'four_rank_messages_accepted': progress['four'],
        }


EARLY_DATED_COVERAGE=0.98
DATED_SOURCES=('TWSE_MI_INDEX','TPEX_DAILY_QUOTES')


def _snapshots_complete(snapshots,target,universe=None,seen=None):
    """Ready for the early build: both markets hold target-day rows, and each is either a
    complete file or (with a verified universe) the date-bound official report covering at least
    EARLY_DATED_COVERAGE of that market's ranking universe.

    TWSE's openapi file often still holds the previous session at 19:30 (12-22, 12-23), so the
    19:30 build uses the MI_INDEX report anyway (cached for the day): waiting for the primary
    only delayed the same build. The report stays marked partial (readiness is not completeness).
    ``seen`` collects the per-market coverage share for the log."""
    from app.services.market_coverage import date_rows
    ready=True
    for m in ('TW','TWO'):
        snap=snapshots.get(m) or {}
        rows=date_rows(snap,target)
        meta=snap.get('_meta') or {}
        if not rows:
            ready=False;continue
        if meta.get('complete') is not False:
            continue
        codes=(universe or {}).get(m)
        dated=set(meta.get('dated_codes') or ())
        if not codes or meta.get('source') not in DATED_SOURCES or not dated:
            ready=False;continue
        # A code the dated report lists without a trade that day is accounted for: it cannot
        # get a close later that evening (TPEx lists ~3% so; 2026-12-29 share stayed below 98%).
        answered=(dated & set(rows)) | set(meta.get('dated_no_close') or ())
        share=len(codes & answered)/len(codes)
        if seen is not None:seen[m]=round(share,4)
        ready=ready and share>=EARLY_DATED_COVERAGE
    return ready


def _early_universe():
    """{market: codes} of the ranking universe, or None when it is not verified (then only
    complete files count as ready, as before).

    Read-only: the stored per-market lists that jobs.refresh_universe keeps (Top 10 still runs
    its own build() later); no download, no file written while polling."""
    try:
        out={}
        for market in ('TW','TWO'):
            part=get('universe:small:'+market) or {}
            if part.get('complete') is not True:
                return None
            codes={str(row.get('symbol','')).rpartition('.')[0] for row in part.get('rows',[])
                   if isinstance(row,dict) and str(row.get('symbol','')).endswith('.'+market)}
            codes.discard('')
            if not codes:
                return None
            # Same union as refresh_universe.build(): the official registry adds companies a
            # closing-price feed omits (suspended, newly listed), so the share is not overstated.
            from app.services.market_coverage import registry
            codes|=set(registry(get('official:catalog:'+market,{}),market))
            out[market]=codes
        return out
    except Exception:
        return None


def _run_top10(users,today,slot,target,now,dry_run,deadline,market_rows,send,require_current_window,out):
    if not users:return
    if not dry_run:
        # Resend stored outboxes first: they need no fresh market data.
        pending_users=[]
        for user in users:
            key=f'recommendations:outbox:{today}:{slot}:{user}'
            if get(key):send(user,key,[],'top10')
            else:pending_users.append(user)
        users=pending_users
        if not users:return
    from jobs.refresh_universe import build
    from app.providers.universe import load
    build()
    snapshots=market_rows()
    missing_markets=[]
    for market,quotes in snapshots.items():
        dates={v['date'] for k,v in quotes.items() if k!='_meta' and isinstance(v,dict) and 'date' in v}
        if str(target) not in dates:
            missing_markets.append(market)
            snapshots[market]={'_meta':{'complete':False,'diagnostics':(quotes.get('_meta') or {}).get('diagnostics',{})}}
    print({'stage':'ranking_market_coverage','target_date':str(target),'missing_markets':missing_markets},flush=True)
    if len(missing_markets)==2:raise RankingBlocked('target_quotes_missing','No target-date market quotes available')
    symbols=sorted(set(s for s in load() if s.endswith(('.TW','.TWO'))))
    out['symbols']=len(symbols)
    partial=bool(missing_markets) or get('universe:scope',{}).get('partial',True) or any(not v.get('_meta',{}).get('complete',True) for v in snapshots.values())
    for user in users:
        if time.monotonic()>deadline:raise TimeoutError('排名工作超過時間預算')
        key=f'recommendations:outbox:{today}:{slot}:{user}'
        if get(key) and not dry_run:
            send(user,key,[],'top10');continue
        items,coverage=collect(symbols,snapshots,target,user,deadline)
        # Market-only public stock codes, not a user's holdings or rules.
        # The bounded existing price worker can repair one missing quote
        # per scheduled run without increasing the daily provider cap.
        gaps=coverage.pop('missing_price_symbols',None)
        public_rows=coverage.pop('public_rows',None)
        if gaps is not None:
            put('market:price_gaps:'+str(target),{'at':time.time(),'target_date':str(target),'symbols':gaps})
        report={**rank(items,settings_for(user),today),'coverage':coverage,'target_date':str(target),'date':str(today),'slot':slot,'slot_label':'11:30' if slot=='morning' else '19:30','universe_partial':partial,'missing_markets':missing_markets,'generated_at':now.isoformat()}
        texts=[ranking_payload(report,settings.public_app_url)]
        if not dry_run:
            require_current_window()
        put('recommendations:'+('preview:' if dry_run else 'latest:')+user,report)
        send(user,key,texts,'top10')
        out['reports'].append({'matched':report['matched'],'round':report['round'],'coverage':coverage,'messages':len(texts)})
        if slot=='evening' and not dry_run and not missing_markets and not out.get('archive'):
            # What the market looked like, for later out-of-sample tests. run() writes it after
            # every push has gone out.
            from app.services.factor_archive import keep_factors
            out.setdefault('archive',[]).append(('factors',partial_call(
                keep_factors,items,coverage,target=target,now=now,scored_at=local_now().isoformat(),
                public_rows=public_rows,missing_prices=gaps or (),partial=partial)))


def _run_four(users,today,slot,target,dry_run,deadline,market_rows,send,out):
    if not users:return
    from app.day_trader.reporting import refresh_cached, summary as four_summary
    from app.day_trader.ranking import LABELS as FOUR_LABELS
    four_inputs=out['inputs']
    if not dry_run:
        # Resend stored outboxes first: they need no fresh market data.
        pending_users=[]
        for user in users:
            four_key=f'four_rankings:outbox:{today}:{slot}:{user}'
            if get(four_key):send(user,four_key,[],'four')
            else:pending_users.append(user)
        users=pending_users
        if not users:return
    began=time.monotonic()
    # Same target-day market rows as Top 10, so watchlist stocks whose
    # cached quote already moved to another session still rank.
    snapshots=market_rows()
    four_inputs['snapshot_seconds']=int(time.monotonic()-began)
    four_started=time.monotonic()
    for user in users:
        if time.monotonic()>deadline:raise TimeoutError('排名工作超過時間預算')
        four_key=f'four_rankings:outbox:{today}:{slot}:{user}'
        if get(four_key) and not dry_run:
            send(user,four_key,[],'four')
            continue
        try:
            candidates=[]
            four_report=refresh_cached(user,str(target),snapshots=snapshots,deadline=deadline,candidates=candidates)
            for mode in FOUR_LABELS:
                rows=(four_report.get('rankings') or {}).get(mode)
                out['rows'][mode]=out['rows'].get(mode,0)+(len(rows) if isinstance(rows,list) else 0)
            _merge_counts(four_inputs,{'symbols_checked':four_report.get('symbols_checked') or 0,
                                       'skipped':four_report.get('skipped') or {},
                                       'missing_reasons':four_report.get('missing_reasons') or {}})
            four_text=four_payload(four_report,four_summary) if any(four_report['rankings'].values()) else None
        except Exception:
            # This user's report is independent. Do not swallow outbox, quota
            # or LINE delivery failures below.
            out['build_failed']+=1
            continue
        if four_text:
            send(user,four_key,[four_text],'four')
            out['reports']+=1
            if slot=='evening' and not dry_run:
                from app.services.factor_archive import FOUR, keep
                out.setdefault('archive',[]).append(('four',partial_call(
                    keep,FOUR+user+':',target,{**four_report,'candidates':candidates})))
    four_inputs['four_seconds']=int(time.monotonic()-four_started)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--slot', choices=['morning', 'evening', 'auto'], required=True)
    parser.add_argument('--send', action='store_true')
    parser.add_argument('--catch-up', action='store_true',
                        help='one named slot, still sendable until midnight (used by ranking-wake.yml)')
    parser.add_argument('--early', action='store_true',
                        help='with --catch-up: may start EARLY_LEAD_MINUTES before the slot; pushes wait for it')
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
                                          now=started, catch_up=catch_up, diagnostics=audit,
                                          early=args.early and args.catch_up and args.slot != 'auto')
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
