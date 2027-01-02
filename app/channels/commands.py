"""常用中文問法＋精確別名，不臆測股票、不在Webhook下載行情。"""
import re,unicodedata
from app.services.stock_identity import ALIASES, resolve_input as resolve
from app.services.watchlist import add,remove,watches,toggle,subscribed
from app.services.research import cached_quote
from app.services.accounts import can_use_personal
from app.services.multifactor import rated,settings_for,rated_many
from app.services import assistant, price_alerts
from app.db import get
from app.services.freshness import format_updated_at, local_now
from app.channels.assistant_menu import menu,quick_reply,app_url
HELP='輸入「2330」查股、「追蹤2330」加自選，或輸入「功能選單」。'
QUOTE_HELP='輸入股票代號，例如 2330；上櫃可輸入 6488.TWO。'
PRIVATE={'排名通知開啟','排名通知關閉','排名通知狀態','追蹤','取消追蹤','我的清單','我的分級','通知開啟','通知關閉','通知設定','盤後摘要開啟','盤後摘要關閉','只看重要訊號'}


def parse(text):
    t=unicodedata.normalize('NFKC',text).strip()
    short=re.sub(r'\s+','',t)
    synonyms={'選單':'功能選單','全部功能':'功能選單','功能':'功能選單','幫助':'功能選單','help':'功能選單','開始使用':'功能選單',
       '我的追蹤':'我的清單','追蹤清單':'我的清單','我的自選':'我的清單','看我的清單':'我的清單',
       '今天有什麼值得看':'今日重點','今天有什麼值得看?':'今日重點','今天看什麼':'今日重點','今天重點':'今日重點','盤後重點':'今日重點',
       '綁定LINE':'綁定','綁定line':'綁定','我要綁定':'綁定','登入':'綁定','設定':'個人設定',
       '開啟通知':'通知開啟','關閉通知':'通知關閉','不要通知':'通知關閉','暫停通知':'通知關閉','通知狀態':'通知設定',
       '只通知重要訊號':'只看重要訊號','開啟盤後摘要':'盤後摘要開啟','關閉盤後摘要':'盤後摘要關閉'}
    if short in synonyms:return synonyms[short],''
    if short in ('下單','我要下單','下單卡片'):return '下單',''
    if short in ('績效','持倉','我的持倉','下單績效'):return '績效',''
    if short in ('查單','我的下單','下單狀態'):return '查單',''
    if short in ('停止下單','緊急停止','停止交易','暫停下單'):return '停止下單',''
    if short in ('恢復下單','恢復交易'):return '恢復下單',''
    if short in ('恢復買進','解除風控'):return '恢復買進',''
    if short in ('交易狀態','下單開關'):return '交易狀態',''
    found=re.fullmatch(r'取消(?:下單)?([0-9a-fA-F]{8,20})',short)
    if found:return '取消下單',found[1].lower()
    found=re.fullmatch(r'(確認)?釋放([0-9a-fA-F]{8,20})',short)
    if found:return ('確認釋放' if found[1] else '釋放'),found[2].lower()
    known={'排名通知開啟','排名通知關閉','排名通知狀態','功能選單','我的清單','我的分級','今日重點','綁定','個人設定','修改密碼','歷史資料','使用說明','通知設定','通知開啟','通知關閉','盤後摘要開啟','盤後摘要關閉','只看重要訊號','資料狀態','存股選股','波段選股','查詢','追蹤','取消追蹤'}
    if short in known:return short,''
    patterns=[('重大訊息',r'^(?:查)?重大訊息\s*(.+?)[。!！]?$'),
              ('內部人',r'^(?:查)?內部人(?:轉讓|申報|持股)?\s*(.+?)[。!！]?$'),
              ('財報',r'^(?:查)?財報(?:變化|摘要)?\s*(.+?)[。!！]?$'),
              ('取消追蹤',r'^(?:請|幫我|我想)?(?:取消追蹤|移除追蹤|移除)\s*(.+?)[。!！]?$'),
              ('追蹤',r'^(?:請|幫我|我想)?(?:新增追蹤|加入追蹤|追蹤)\s*(.+?)[。!！]?$'),
              ('查詢',r'^(?:請|幫我|我想)?(?:查詢|分析|查一下|看看|查)\s*(.+?)[。!！]?$')]
    for command,pattern in patterns:
        found=re.fullmatch(pattern,t)
        if found:return command,found[1].strip()
    if re.fullmatch(r'(?:\d{4,6}[A-Za-z]?(?:\.(?:TW|TWO))?|[A-Z]{1,6})',short,re.I) or short.replace('臺','台') in ALIASES:return '查詢',short
    return '未知',''


def _web(text):
    url = app_url()
    return f"{text}\n{url}" if url else text


def login_help():
    return _web('請到股海燈塔網站用 LINE 綁定。首次輸入 0000，再改成 8 位數密碼。')


def _quote_warning(d):
    evidence = d.get('freshness') or {}
    state = evidence.get('state')
    day = d.get('date') if isinstance(d.get('date'), str) else ''
    today = local_now().date().isoformat()
    if state == 'invalid_date' or day > today:
        return '行情日期異常，請核對。'
    if d.get('data_status') == 'stale' or state in ('outdated', 'source_unconfirmed'):
        expected = evidence.get('expected_date')
        return '舊快取。' + (f'應有行情日：{expected}' if expected and expected != day else '')
    if state == 'calendar_missing' or not day:
        return '行情日期未確認。'
    if not state and day != today:
        return '非今日行情。'
    if d.get('data_status') == 'partial':
        return '部分行情資料缺漏。'
    return ''


def format_quote(d):
    rating = d.get('rating', {})
    heading = f"{d['name']}（{assistant.display_symbol(d['symbol'])}）"
    from app.services.grade_text import grade_text
    grade = f"規則分級 {grade_text(d)}｜完整度 {rating.get('coverage', 0)}%"
    if d.get('price') is None:
        note = '僅年度財報，暫無行情' if d.get('data_status') == 'fundamentals_only' else '暫無行情'
        return f"{heading}\n{note}\n{grade}"
    date = d.get('date') or '未確認'
    parts = [heading, f"行情日 {date}｜{d['currency']} {d['price']:.2f}（非即時）", grade]
    updated = format_updated_at(d.get('updated_at'))
    if updated != '未記錄':
        parts.append(f"更新時間 {updated}")
    warning = _quote_warning(d)
    if warning:
        parts.append(warning)
    if d.get('symbol', '').endswith(('.TW', '.TWO')) and d.get('adjustment_status') != 'verified':
        parts.append('還原均線未核對。')
    return '\n'.join(parts)


def order_card_link(user):
    """Only the configured owner gets the order card link; others get the normal unknown reply."""
    import os
    from app.api.trade import live_orders_on, ready
    if not ready() or user != os.getenv('TRADE_OWNER_LINE_ID', '').strip():
        return '目前沒有開放下單。'
    mode = '正式下單：確認後於指定交易日開盤後向元大送出委託' if live_orders_on() else '測試階段：只儲存條件，不會送單'
    return f'開啟下單卡片（{mode}）：https://liff.line.me/' + os.getenv('LIFF_ID', '').strip()

def order_command(user, command, arg):
    """Owner-only: list live card orders, or cancel one by the id prefix shown in LINE notices."""
    import json, os
    from app.api.trade import ready
    if not ready() or user != os.getenv('TRADE_OWNER_LINE_ID', '').strip():
        return '目前沒有開放下單。'
    from app.trading import live_ledger
    rows = live_ledger.owner_intents(user)
    if command == '查單':
        if not rows:
            return '目前沒有系統下單。'
        words = {'armed': '待買進', 'active': '掛買單中', 'holding': '持有中，掛賣單', 'cancel_requested': '取消中',
                 'done': '已結束', 'cancelled': '已取消', 'frozen': '已暫停（需人工確認）', 'expired': '已過期未送',
                 'rebuy_held': '已停止續掛買單，賣單照常（股數對不上，請看元大 App）',
                 'cancel_unsettled': '已取消（那天沒完成對帳，股數以元大 App 為準）'}
        lines = []
        for row in rows[:10]:
            intent = json.loads(row.payload)
            targets = [t for t in (intent['sell_price'], intent.get('sell_gain_pct') and f"漲{intent['sell_gain_pct']}%") if t]
            lines.append(f"{row.id[:8]} {intent['symbol']} 買{intent['buy_price']} 賣{'或'.join(targets)} "
                         f"{intent['shares']}股：{words.get(row.reason if row.reason in words else row.state, row.state)}（買進{row.bought} 已賣{row.sold}）")
        try:
            lost = live_ledger.undelivered_notices(user)
        except Exception:
            lost = 0
        note = f'\n注意：最近 7 天有 {lost} 則下單通知尚未確認送達，請以這裡和元大 App 為準。' if lost else ''
        return '\n'.join(lines) + '\n取消請傳「取消 編號」。' + note
    matches = live_ledger.find_owner_intents(user, arg)
    if len(matches) != 1:
        return '找不到這個編號，請傳「查單」看編號。' if not matches else '編號重複，請多打幾碼。'
    state = live_ledger.request_cancel(matches[0].id, user)
    if state == 'cancel_requested':
        return cancel_reply(user, matches[0].id)
    return {'cancelled': '已取消，不會再送單。', 
            'done': '這筆已經結束，不需要取消。', 'frozen': '這筆已暫停，系統不會再處理；如有未成交委託請到元大 App 取消。',
            'expired': '這筆已過期，沒有送單。', 'tampered': '這筆紀錄異常，系統不會再處理；如有未成交委託請到元大 App 取消。'}.get(
                state, '取消失敗，請稍後再試。')


def _resting_today(owner, intent_id=None):
    """Today's orders that may still trade at Yuanta, as the ledger last saw them: [(intent row, order)]."""
    from app.services.freshness import local_now as now
    from app.trading import live_ledger as ledger
    from app.trading.live_reconciliation import TERMINAL_STATUS
    mine = {row.id: row for row in ledger.owner_intents(owner, limit=200)}
    return [(mine[o.intent_id], o) for o in ledger.orders_on(now().date().isoformat())
            if o.intent_id in mine and (intent_id is None or o.intent_id == intent_id)
            and o.state in ledger.OPEN_ORDER_STATES and o.report_status not in TERMINAL_STATUS and o.filled < o.shares]


def cancel_reply(owner, intent_id):
    """What a cancel of a started order really does now: depends on whether an order is resting at
    Yuanta, on the time (cancels end 13:25) and on whether the order program is running."""
    import time
    from app.db import get
    from app.services import spark_live
    from app.services.freshness import local_now as now
    from app.trading.live_executor import CANCEL_END
    unsure = '已收到取消，之後不再掛單。但現在無法確認今天的委託狀態，請到元大 App 確認並自行刪單。'
    try:
        resting = _resting_today(owner, intent_id)
        if not resting:
            return '已收到取消，之後不再掛單。紀錄裡今天沒有還在元大等待成交的委託；處理完成後用 LINE 通知。'
        count = len(resting)
        if now().time() >= CANCEL_END:
            return (f'已收到取消，之後不再掛單。但已過撤單截止時間 {CANCEL_END:%H:%M}，今天 {count} 筆委託系統撤不掉，'
                    '可能還會成交，請到元大 App 確認。收盤對帳後用 LINE 通知結果。')
        if any(o.cancel_state in ('rejected', 'gave_up') for _, o in resting):
            return ('這筆的撤單已被元大拒絕或試了多次沒有成功，委託仍可能成交。請現在到元大 App 刪單。之後不再掛單。')
        heartbeat = get(spark_live.HEARTBEAT_KEY, {})
        alive = spark_live.watcher_alive(time.time(), heartbeat) and heartbeat.get('orders', True) is not False
    except Exception:
        return unsure
    if alive:
        return (f'已收到取消，系統會向元大撤掉今天還沒成交的 {count} 筆委託，之後不再掛單。'
                '這還不等於已撤單，完成後用 LINE 通知；急的話請直接到元大 App 刪單。')
    try:
        from app.api.trade import wake_executor
        wake_executor()   # trade-wake.yml: starts the order program again, within its daily restart cap.
    except Exception:
        pass
    return (f'已收到取消，之後不再掛單。但下單程式現在沒有在執行，今天 {count} 筆委託還在元大，可能會成交。'
            '請現在就到元大 App 刪單；系統會嘗試重新啟動下單程式來撤單，但不保證來得及。')


KILL_KEY = 'trade:kill'          # Read by the executor before every send; unreadable counts as on.
KILL_EVENT_KEY = 'trade:kill:event'
KILL_WRITE_SECONDS = 10          # Bound on the locked read-and-write (statements, not the commit).


def _is_owner(user):
    import os
    owner = os.getenv('TRADE_OWNER_LINE_ID', '').strip()
    return bool(owner) and user == owner


def kill_command(user, command, sent_at=None, *, require_stamp=False):
    """Owner-only emergency stop for system orders (buys and sells); cancels keep running.

    Stopping needs only the owner id, so it still works when the order card is not set up.
    The switch is stored as a plain True/False: the executor reads it with bool().
    sent_at: the LINE event's timestamp (ms). An
    older event never overrides a newer one (equal times: stop wins), so a delayed
    「恢復下單」 cannot undo a later 「停止下單」. Read and write happen in one locked
    database transaction (app.db.update_locked)."""
    import time
    if not _is_owner(user):
        return '目前沒有開放下單。'
    from app.db import get as read, get_many, update_locked
    from app.services.freshness import local_now as now
    if command == '交易狀態':
        try:
            docs = get_many([KILL_KEY, KILL_EVENT_KEY])  # One read: switch and its record agree.
            on = bool(docs.get(KILL_KEY, False))  # Same reading as the executor.
            event = docs.get(KILL_EVENT_KEY)
        except Exception:
            return '讀不到下單開關。系統讀不到時一律不送新委託。'
        from app.api.trade import live_orders_on
        mode = '正式下單' if live_orders_on() else '測試階段（只儲存條件）'
        when = event.get('at') if isinstance(event, dict) and isinstance(event.get('at'), str) else ''
        state = '已停止：不送新的買單與賣單，撤單照常' if on else '運作中'
        return f"下單開關：{state}{f'（{when} 設定）' if when else ''}\n模式：{mode}\n{_resting_text(user)}\n{_holding_text()}\n進場風控：{entry_risk_text(user)}"
    if command not in ('停止下單', '恢復下單'):
        return '目前沒有開放下單。'
    stop = command == '停止下單'
    valid = type(sent_at) is int and sent_at > 0
    if require_stamp and not valid and not stop:
        # Without LINE's event time a delayed resume could look newer than a later stop.
        return '無法確認這個指令的送出時間，沒有恢復。請再傳一次「恢復下單」。'
    stamp = sent_at if valid else int(time.time() * 1000)  # A stop without a time still applies now.
    unsure = ('無法確認是否已停止。請立刻到元大 App 刪單，並再傳一次「停止下單」，之後傳「交易狀態」確認。' if stop
              else '無法確認開關狀態，可能已恢復下單。請傳「交易狀態」確認。')
    record = {'action': 'stop' if stop else 'resume', 'source': 'line', 'line_ts': stamp,
              'at': now().strftime('%Y-%m-%d %H:%M')}

    def decide(last):
        # Runs with the switch record locked: an older event never overrides a newer one
        # (equal times: stop wins), however the two commands interleave.
        last_ts = last.get('line_ts') if isinstance(last, dict) else None
        if type(last_ts) is int and (last_ts > stamp or (last_ts == stamp and not stop)):
            return None, 'older'
        return {KILL_KEY: stop, KILL_EVENT_KEY: record}, 'written'
    try:
        if update_locked(KILL_EVENT_KEY, decide, timeout_seconds=KILL_WRITE_SECONDS) == 'older':
            return '這個指令比目前的開關設定還早送出，已忽略。請傳「交易狀態」看目前狀態。'
        confirmed = read(KILL_KEY, None) is stop
        newer = None
        if not confirmed:
            # This read is outside the lock: a newer command may have landed since our write.
            # Its record only ever moves forward, so a later line_ts proves ours was applied and
            # then superseded (the switch follows the newest event either way).
            last = read(KILL_EVENT_KEY, None)
            last_ts = last.get('line_ts') if isinstance(last, dict) else None
            if type(last_ts) is int and last_ts > stamp and last.get('action') in ('stop', 'resume'):
                newer = last
    except Exception:
        return unsure
    if not confirmed and newer is None:
        return unsure
    told = _stamp_text(stamp)
    if stop:
        text = (f'已停止下單（{told} 的指令）：之後的送單檢查會擋下新的買單與賣單。'
                '當下已在送出途中的委託仍可能送出，已經在元大的委託也不會自動刪除，請到元大 App 確認，'
                '或傳「取消 編號」。恢復請傳「恢復下單」。\n' + _resting_text(user))
    else:
        text = f'已恢復下單（{told} 的指令），立即生效：交易時段內符合原本條件的委託可能馬上送出。'
    if newer is not None:
        now_state = '已停止' if newer['action'] == 'stop' else '運作中'
        text += (f'\n但之後又有更新的指令（{_stamp_text(newer["line_ts"])}），目前開關以那一筆為準：{now_state}。'
                 '請傳「交易狀態」確認。')
    return text


def _resting_text(owner):
    """The existing orders a stop does not touch, one line each with the cancel code."""
    try:
        resting = _resting_today(owner)
    except Exception:
        return '現有委託：讀不到，請到元大 App 確認。'
    if not resting:
        return '現有委託：紀錄裡今天沒有還在元大等待成交的委託。'
    lines = [f"・{o.symbol} {'買' if o.side == 'buy' else '賣'} {o.shares - o.filled} 股 @ {o.price}："
             + ('已暫停，請到元大 App 刪單' if row.state == 'frozen' else '取消中' if row.state == 'cancel_requested'
                else f'取消 {row.id[:8]}') for row, o in resting[:5]]
    more = f'\n另有 {len(resting) - 5} 筆，請傳「查單」。' if len(resting) > 5 else ''
    return f'現有委託：今天還有 {len(resting)} 筆在元大，可能成交，停止下單不會撤掉：\n' + '\n'.join(lines) + more


def _holding_text():
    from app.trading import live_ledger as ledger
    from app.services.freshness import local_now as now
    from app.trading.live_exposure import MAX_HOLDING_COST, total
    from app.trading.live_release import leftovers, read_freed
    try:
        problem, intents, orders = ledger.snapshot()
        if problem:
            raise RuntimeError(problem)
        done = read_freed(ledger.current_key(), intents, orders)
        text = f'總持倉成本（含未成交買單，帳本估算）：{total(intents, orders, done):,.0f} / 上限 {MAX_HOLDING_COST:,.0f} 元'
        old = [x for x in leftovers(intents, orders, done, now().date().isoformat()) if x[3]]
        if old:
            text += f'\n其中已停掉的舊單占 {sum(x[2] for x in old):,.0f} 元。確定沒買到或已在元大 App 賣掉的，可以釋放：'
            text += ''.join(f'\n・{_old_order(*x[:3])}：釋放 {x[0].id[:8]}' for x in old[:5])
            text += f'\n另有 {len(old) - 5} 筆，釋放後會再列出。' if len(old) > 5 else ''
        return text
    except Exception:
        return '總持倉成本：讀不到'


def _old_order(row, shares, cost):
    import json
    return f"{json.loads(row.payload)['symbol']} 最多 {shares} 股、{cost:,.0f} 元"


def release_command(user, command, prefix):
    """Owner-only 「釋放 編號」 then 「確認釋放 編號」: an ended order stops using the holding cap
    (live_release). Only the confirmation writes. Sends nothing and changes no order."""
    if not _is_owner(user):
        return '目前沒有開放下單。'
    from app.services.freshness import local_now as now
    from app.trading import live_ledger as ledger
    from app.trading import live_release as rel
    try:
        key = ledger.current_key()
        problem, intents, orders = ledger.snapshot()
        if problem:
            raise RuntimeError(problem)
        found = [r for r in intents.values() if r.owner == user and r.id.startswith(prefix)]
        if len(found) != 1:
            return '編號重複，請多打幾碼。' if found else '找不到這個編號，請傳「交易狀態」看可以釋放的舊單。'
        row, done = found[0], rel.read_freed(key, intents, orders)
        if row.id in done:
            return '這筆已經釋放過了，不占用總持倉上限。'
        if row.state not in ledger.FINAL_STATES:
            return f'這筆還在進行中，不能釋放。不想要的話請傳「取消 {row.id[:8]}」。'
        left = next((x for x in rel.leftovers(intents, orders, done, now().date().isoformat()) if x[0].id == row.id), None)
        if left is None:
            return '這筆沒有占用總持倉上限，不需要釋放。'
        if not left[3]:
            return '這筆今天還有委託，可能會成交，明天才能釋放。'
        what = _old_order(*left[:3])
        if command == '釋放':
            return (f'舊單 {row.id[:8]}：{what}。\n請先到元大 App 確認：這筆沒有買到，或已經賣掉。'
                    '如果股票還在，請不要釋放，否則總持倉會超過你設定的上限。\n'
                    f'確定的話請傳「確認釋放 {row.id[:8]}」。這不會送出或取消任何委託。')
        rel.confirm(key, row, [o for o in orders if o.intent_id == row.id], now().strftime('%Y-%m-%d %H:%M'))
        if row.id not in rel.read_freed(key, intents, orders):
            raise RuntimeError('not stored')
        return f'已釋放舊單 {row.id[:8]}（{what}）。\n{_holding_text()}'
    except Exception:
        return '現在無法確認釋放結果，請稍後傳「交易狀態」查看。沒有送出或取消任何委託。'


def _stamp_text(stamp):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(stamp / 1000, ZoneInfo('Asia/Taipei')).strftime('%m/%d %H:%M:%S')


def entry_risk_text(owner):
    """One line for 「交易狀態」: whether the entry-risk rules pause new buys right now."""
    import os
    from app.db import get
    from app.services.freshness import local_now as now
    from app.trading import live_entry_gate as eg
    from app.trading import live_ledger as ledger
    try:
        problem, intents, orders = ledger.snapshot()
        if problem:
            raise RuntimeError(problem)
        verdict = eg.decide(list(intents.values()), orders, owner, now().date(),
                            eg.read_reset(get(eg.RESET_KEY, None), os.getenv('TRADE_SIGNING_KEY', '')))
    except Exception:
        return '讀不到（系統讀不到時不送新買單）'
    if not verdict['blocked']:
        return '正常'
    why = '、'.join(eg.TEXT.get(r, r) for r in verdict['reasons'])
    return f"暫停新買單（{why}）" + ('，傳「恢復買進」可恢復' if set(verdict['reasons']) <= eg.RESETTABLE else '')


def entry_reset_command(user, sent_at=None):
    """Owner-only 「恢復買進」: lift an entry-risk pause (drawdown / losing run) by storing a
    signed reset record. Never lifts a pause caused by an unreadable or anomalous ledger, or
    by unsettled orders: those clear by themselves once the books are whole."""
    import os
    if not _is_owner(user):
        return '目前沒有開放下單。'
    if not (type(sent_at) is int and sent_at > 0):
        # Without LINE's event time a delayed copy could undo a newer command.
        return '無法確認這個指令的送出時間，沒有恢復。請再傳一次「恢復買進」。'
    from app.db import get, update_locked
    from app.services.freshness import local_now as now
    from app.trading import live_entry_gate as eg
    from app.trading import live_ledger as ledger
    key = os.getenv('TRADE_SIGNING_KEY', '')
    owner = user
    today = now().date()

    books = {}

    def verdict():
        problem, intents, orders = ledger.snapshot()
        if problem:
            return {'blocked': True, 'reasons': ['unavailable']}
        books['intents'], books['orders'] = list(intents.values()), orders
        return eg.decide(books['intents'], orders, owner, today, eg.read_reset(get(eg.RESET_KEY, None), key))
    try:
        if len(key) < 32:
            raise RuntimeError('no key')
        before = verdict()
    except Exception:
        return '讀不到下單紀錄，沒有恢復。請稍後再試，或傳「交易狀態」確認。'
    if not before['blocked']:
        return '目前沒有被進場風控暫停，不需要恢復。'
    stuck = [r for r in before['reasons'] if r not in eg.RESETTABLE]
    if stuck:
        why = '、'.join(eg.TEXT.get(r, r) for r in stuck)
        return (f'沒有恢復：目前暫停的原因包含「{why}」，這種情況不能用 LINE 恢復，'
                '帳務恢復正常後會自動解除。請到元大 App 確認並通知維護。')
    if sent_at > (now().timestamp() + 60) * 1000:
        return '這個指令的送出時間不對，沒有恢復。請再傳一次「恢復買進」。'
    through = eg.reset_through_for(sent_at, books['intents'], books['orders'], owner)
    previous = eg.read_reset(get(eg.RESET_KEY, None), key)
    if previous and previous > through:
        through = previous  # Never move the reset back.
    record = eg.sign_reset(key, through, sent_at, now().strftime('%Y-%m-%d %H:%M'))

    def decide(last):
        last_ts = last.get('line_ts') if isinstance(last, dict) else None
        if eg.read_reset(last, key) not in (None, '') and type(last_ts) is int and last_ts >= sent_at:
            return None, 'older'  # A newer (or this same) 「恢復買進」 is already stored.
        return {eg.RESET_KEY: record}, 'written'
    try:
        if update_locked(eg.RESET_KEY, decide, timeout_seconds=eg.RESET_WRITE_SECONDS) == 'older':
            return '這個指令比已記錄的「恢復買進」還早或相同，已忽略。'
        after = verdict()
    except Exception:
        return '無法確認是否已恢復買進。請傳「交易狀態」確認。'
    if after['blocked']:
        why = '、'.join(eg.TEXT.get(r, r) for r in after['reasons'])
        return (f'已記錄恢復（算到 {through}），但目前仍然暫停：{why}。'
                '指令送出時還沒結算完的交易日不會被恢復，請等結算完成後再傳一次「恢復買進」。')
    return (f'已恢復買進（{_stamp_text(sent_at)} 的指令）：{through} 以前的已實現損益不再計入回撤與連虧。'
            '被暫停的買單如果買進規則還允許，下一輪就可能送出；不要的話請傳「取消 編號」。')


def kill_replay(user, text, sent_at, response):
    """A stored stop/resume reply that is sent again later (LINE reply retry): if a newer
    command has changed the switch since, say so instead of repeating a stale success."""
    command, _ = parse(text or '')
    if command == '交易狀態' and _is_owner(user) and isinstance(response, dict):
        return {**response, 'text': kill_command(user, '交易狀態')}  # A status is read again, never replayed.
    if (command == '恢復買進' and _is_owner(user) and isinstance(response, dict)
            and str(response.get('text', '')).startswith('已恢復買進')):
        return {**response, 'text': '這是先前「恢復買進」指令的回覆，之後狀態可能已變更，請傳「交易狀態」確認進場風控。'}
    if (command not in ('停止下單', '恢復下單') or not _is_owner(user) or not isinstance(response, dict)
            or not str(response.get('text', '')).startswith(('已停止下單', '已恢復下單'))):
        return response  # Only a stored success can go stale; other replies stay as they were.
    from app.db import get_many
    try:
        docs = get_many([KILL_KEY, KILL_EVENT_KEY])
        on = bool(docs.get(KILL_KEY, False))
        event = docs.get(KILL_EVENT_KEY)
    except Exception:
        return {**response, 'text': f'這是先前「{command}」指令的回覆，目前無法確認下單開關狀態，'
                                    '請傳「交易狀態」重新確認。'}
    latest = event.get('line_ts') if isinstance(event, dict) else None
    if on == (command == '停止下單') and latest == sent_at:
        return response
    state = '已停止' if on else '運作中'
    when = _stamp_text(sent_at) if type(sent_at) is int and sent_at > 0 else '稍早'
    return {**response, 'text': f'你在 {when} 傳的「{command}」已執行，但之後開關設定又變更了。'
                                f'目前下單開關：{state}。請傳「交易狀態」確認。'}


def performance_text(user):
    """Owner-only: realized P&L, open positions with cost weights, fill quality, shadow risk."""
    import os
    owner = os.getenv('TRADE_OWNER_LINE_ID', '').strip()
    if not owner or user != owner:
        return '目前沒有開放下單。'
    from app.trading.live_performance import read_live_performance
    from app.trading.live_report_text import format_report
    try:
        report = read_live_performance(owner, with_closes=True)
    except Exception:
        report = None
    # The same verdict the executor enforces (since the last 「恢復買進」), not the all-history
    # shadow view, which said 「只記錄不擋單」 after the gate went live (2026-12-22).
    return format_report(report) + '\n進場風控：' + entry_risk_text(owner)


def handle(user,text):
    command,arg=parse(text)
    # These instructions do not need a member lookup or market data.
    if command=='查詢' and not arg:
        return QUOTE_HELP
    if command in ('功能選單','使用說明'):
        return HELP
    if command=='下單':
        return order_card_link(user)
    if command=='績效':
        return performance_text(user)
    if command in ('查單','取消下單'):
        return order_command(user,command,arg)
    if command in ('釋放','確認釋放'):
        return release_command(user,command,arg)
    if command in ('停止下單','恢復下單','交易狀態'):
        return kill_command(user,command)
    if command=='恢復買進':
        return entry_reset_command(user)
    personal=can_use_personal(user)
    if command in PRIVATE and not personal:return login_help()
    if command in ('綁定','個人設定','修改密碼','歷史資料'):
        if command=='綁定':
            return _web('LINE 已綁定。') if personal else login_help()
        return _web({'個人設定':'到網站的「評分與通知設定」。',
                     '修改密碼':'到網站修改密碼。需輸入舊密碼，新密碼為 8 位數。',
                     '歷史資料':'到網站下載 CSV 範本並匯入年度資料。'}[command])
    if command in ('排名通知開啟','排名通知關閉','排名通知狀態'):
        from app.services.market_recommendations import enable,preferences
        if command!='排名通知狀態':enable(user,command=='排名通知開啟')
        enabled = preferences(user)['enabled']
        return ('排名通知：開啟\n交易日 11:30、19:30；可能延遲。' if enabled
                else '排名通知：關閉')
    if command in ('追蹤','取消追蹤'):
        if not arg:return '請加股票代號，例如「追蹤2330」或「取消追蹤2330」。'
        symbol=resolve(arg)
        if command=='追蹤':symbol=add(user,symbol);return '已追蹤 '+assistant.display_symbol(symbol)
        target, removed = remove(user, symbol)
        return ('已取消追蹤 ' if removed else '追蹤清單中沒有 ') + assistant.display_symbol(target)
    if command=='我的清單':
        rows=watches(user)
        return '追蹤清單：\n'+'、'.join(assistant.display_symbol(x) for x in rows) if rows else '清單還是空的。可輸入「追蹤2330」。'
    if command in ('我的分級','今日重點'):
        if personal:return assistant.summary(user, compact=True)
        report=get('scan:latest',{});items=rated_many(report.get('candidates',[])[:30],'public')
        rows=[d for d in items if d['rating']['grade'] in ('買','強力買')]
        return ('公開市場重點（僅本批）\n' +
                ('\n'.join(f"{d['name']}｜{assistant.display_symbol(d['symbol'])}：{d['rating']['grade']}"
                           for d in rows[:3]) or '本批無可確認符合的標的。'))
    if command=='通知設定':
        c=settings_for(user);p=assistant.preferences(user)
        return (f"通知：{'開' if user in subscribed() else '關'}｜每日訊號上限 {c['daily_cap']} 則（定時報告另計）\n"
                f"盤後摘要：{'開' if p['daily_brief'] else '關'}｜空清單提醒：{'開' if p['empty_reminder'] else '關'}")
    if command in ('通知開啟','通知關閉'):
        toggle(user,command=='通知開啟')
        if command=='通知關閉':
            from app.services.market_recommendations import enable
            enable(user,False)
        return '已關閉追蹤與排名通知。' if command=='通知關閉' else '已開啟追蹤通知。'
    if command in ('只看重要訊號','盤後摘要開啟','盤後摘要關閉'):
        p=assistant.preferences(user)
        if command=='只看重要訊號':p.update(daily_brief=False,empty_reminder=False);toggle(user,True)
        else:p['daily_brief']=command=='盤後摘要開啟'
        if command=='盤後摘要開啟':toggle(user,True)
        assistant.save(user,p)
        return '已切換為只看重要訊號。' if command=='只看重要訊號' else command+'。'
    if command=='查詢':
        data=cached_quote(resolve(arg))
        if data:return format_quote(rated(data,user if personal else 'public'))
        return _web('暫無行情快取，可到網站查詢。' if app_url() else '暫無行情快取。')
    if command in ('重大訊息','內部人'):
        from app.services import disclosures
        kind='material' if command=='重大訊息' else 'insider'
        rows=disclosures.recent(kind,resolve(arg))
        if not rows:return f'{assistant.display_symbol(resolve(arg))} 近期沒有{command}資料。'
        return '\n\n'.join(disclosures.format_event(r) for r in rows)
    if command=='財報':
        from app.services import earnings_change
        return earnings_change.line_text(resolve(arg))
    if command=='資料狀態':
        r=get('scan:latest',{})
        dates='、'.join(r.get('data_dates', [])) or '未記錄'
        text=(f"更新：{format_updated_at(r.get('updated_at'))}\n"
              f"涵蓋 {r.get('fresh_count', 0)}/{r.get('universe_size', 0)} 檔（僅本批）｜行情日：{dates}")
        return text+((_gap_lines(user)+_schedule_line()) if personal else '')
    if command in ('存股選股','波段選股'):
        report=get('scan:latest',{});key='income' if command=='存股選股' else 'swing'
        from app.services.multifactor import rated_report
        report=rated_report(report,user if personal else 'public')
        if key=='income':
            items=rated_many(report.get('candidates',[])[:30],user if personal else 'public')
            rows=[d['name']+'｜'+assistant.display_symbol(d['symbol'])+'：'+d['rating']['grade'] for d in items if d['rating']['grade'] in ('買','強力買')]
        else:rows=[s.replace('.TWO','／上櫃').replace('.TW','／上市') for s in report.get(key,[])]
        return command+'｜最近批次，非全市場\n更新 '+format_updated_at(report.get('updated_at'))+'\n'+('\n'.join(rows[:5]) or '本批無可確認符合的標的。')
    return '看不懂這句。可輸入股票代號，或點「全部功能」。'


GAP_LABELS = {'month:all_cached_months_empty': '日線官方月檔是空的（原因未確認）',
              'month:months_source_no_data': '日線官方查無資料（可能停牌或下市）',
              'month:months_no_trade': '日線近幾個月都沒有成交', 'month:older_month_missing': '日線舊月份未補',
              'month:only_future_rows': '日線月檔只有更晚的資料', 'month:snapshot_missing': '日線缺當月快照',
              'month:not_continuous': '日線不連續', 'minute:thin_session': '分鐘線成交分鐘不足（已存，不列入當沖）',
              'minute:missing': '分鐘線未取得', 'minute:unverified': '分鐘線收盤價未核對'}


def _schedule_line():
    """The previous session's scheduling problems (jobs/schedule_watch.py), or ''."""
    from jobs.schedule_watch import LATEST, summary_line
    try:
        return summary_line(get(LATEST, None))
    except Exception:
        return ''


def _gap_lines(user):
    """The user's own tracked stocks with a data gap, from their last four-mode report."""
    report = get('four_rankings:latest:' + user, {}) or {}
    gaps = report.get('gaps') if isinstance(report.get('gaps'), dict) else {}
    if not gaps:
        return ''
    lines = [f"{assistant.display_symbol(symbol)}：" + '、'.join(GAP_LABELS.get(c, '日線其他缺口' if str(c).startswith('month:')
                                                                   else '其他缺口') for c in codes)
             for symbol, codes in sorted(gaps.items()) if isinstance(codes, list)][:30]   # Watchlist cap.
    return f"\n追蹤清單缺漏 {len(lines)} 檔（行情日 {report.get('as_of') or '未記錄'}）：\n" + '\n'.join(lines)


_ALERT_HELP = '設定：股價提醒 2330 上限 1000 下限 900\n查詢：查股價提醒\n取消：股價提醒 2330 取消'
_ALERT_PAUSED = '即時行情尚未接通，不會推播。'
_ALERT_LIVE = ('盤中用元大即時成交價檢查，碰到上限或下限當天各推播一次，只提醒、不下單。'
               '盤中程式已在執行時約一分鐘內生效，否則從下一個交易日開盤起。')


def _alert_note(user):
    import os
    # Only the owner's alerts are watched (the SPARK watcher holds the owner's login).
    return _ALERT_LIVE if user == os.getenv('TRADE_OWNER_LINE_ID', '').strip() else _ALERT_PAUSED


def is_price_alert_command(text):
    return price_alerts.is_command(unicodedata.normalize('NFKC', text))


def price_alert_response(user, text, *, group=False):
    if not can_use_personal(user):
        return '請先私訊股海燈塔並完成 LINE 綁定。' if group else login_help()
    try:
        action, argument, changes = price_alerts.parse_command(unicodedata.normalize('NFKC', text))
        if action == 'help' or (group and action == 'list'):
            return '請私訊股海燈塔查看提醒設定。' if group else _ALERT_HELP
        if action == 'list':
            rules = price_alerts.list_rules(user)
            if argument:
                symbol = resolve(argument)
                rules = {symbol: rules[symbol]} if symbol in rules else {}
            parts = [f"{assistant.display_symbol(symbol)}｜" + '｜'.join(
                f"{label} {rule[key]}" for key, label in (('upper', '上限'), ('lower', '下限')) if key in rule)
                for symbol, rule in rules.items()]
            return '\n'.join([*(parts or ['沒有股價提醒。']), _alert_note(user)])
        symbol = resolve(argument)
        if action == 'set':
            price_alerts.change_rule(user, symbol, updates=changes)
            return '已儲存個人設定，請私訊查詢。' if group else f"已儲存 {assistant.display_symbol(symbol)} 股價提醒。\n{_alert_note(user)}"
        price_alerts.change_rule(user, symbol, remove=changes.get('side'), remove_all=changes.get('side') is None)
        return '已更新個人提醒，請私訊查詢。' if group else f"已更新 {assistant.display_symbol(symbol)} 股價提醒。"
    except ValueError as exc:
        return '未完成設定，請私訊確認格式與追蹤狀態。' if group else str(exc)


def respond(user,text,sent_at=None):
    if is_price_alert_command(text):
        return {'type':'text','text':price_alert_response(user, text)[:4900],'quickReply':quick_reply()}
    command,_=parse(text)
    if command=='功能選單':return menu()
    if command in ('停止下單','恢復下單'):  # Needs the event time to keep commands in order.
        return {'type':'text','text':kill_command(user,command,sent_at,require_stamp=True),'quickReply':quick_reply()}
    if command=='恢復買進':
        return {'type':'text','text':entry_reset_command(user,sent_at),'quickReply':quick_reply()}
    try:result=handle(user,text)
    except ValueError as e:result=str(e)
    return {'type':'text','text':result[:4900],'quickReply':quick_reply()}

