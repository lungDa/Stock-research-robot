"""Failure drill for the live order executor: a simulated broker that outlives the program, faults at
every database commit, SQL statement and broker call, and money rules checked against the BROKER's truth.

Nothing here can reach a real broker: `DrillBroker` is plain Python, the ledger is the test database.
`python -m tests.order_drill --seeds 2000` runs many random episodes; tests/test_order_drill.py runs a
bounded number in CI. An episode is fully determined by its seed.

The rules (`Violation`) never use the executor's own arithmetic (position, usage, exposure): they
recompute everything from the orders and fills the simulated broker holds.
"""
import json
import random
import re
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import event, select

from app import db
from app.channels import commands
from app.providers import yuanta_spark as ys
from app.providers import yuanta_spark_orders as so
from app.services.freshness import TAIPEI
from app.trading import live_executor as lx
from app.trading import live_ledger as ledger

KEY, OWNER, ACCOUNT = 'k' * 40, 'U' + 'a' * 32, 'S981R1234567'
DAYS = (date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18))
CLOCKS = ('08:55', '09:00', '09:01', '09:10', '09:40', '10:30', '11:30', '12:40', '13:10', '13:19', '13:22',
          '13:26', '13:40', '13:45', '13:51', '13:58', '14:06', '14:15', '14:16')
MAX_ORDER, MAX_DAY, MAX_COUNT, MAX_HOLD = Decimal(60000), Decimal(110000), 5, Decimal(90000)
ENV = {'TRADE_SIGNING_KEY': KEY, 'TRADE_OWNER_LINE_ID': OWNER, 'SPARK_MAX_SHARES_PER_ORDER': '1000',
       'SPARK_MAX_NOTIONAL_PER_ORDER': str(MAX_ORDER), 'SPARK_MAX_ORDERS_PER_DAY': str(MAX_COUNT),
       'SPARK_MAX_NOTIONAL_PER_DAY': str(MAX_DAY)}
OPEN, CANCELLED = 20, 30


class Death(BaseException):
    """The process is gone: no handler runs (BaseException), its lease lapses, memory is lost."""


class Outage(Exception):
    """A database or network error the program may catch."""


class Violation(BaseException):
    """A money rule broken at the broker. BaseException: the executor treats any Exception of a send
    as an unclear answer, which would hide it."""


class Faults:
    """Counts every fault point of the program and fires the planned ones: {point number: kind}."""

    def __init__(self, plan=None):
        self.plan, self.n, self.names, self.fired = dict(plan or {}), 0, [], []
        self.armed = self.down = False

    def hit(self, name):
        if not self.armed:
            return
        self.n += 1
        self.names.append(name)
        kind = self.plan.pop(self.n, None)
        if kind:
            self.fired.append(f'{kind}@{name}')
        if kind == 'die':
            raise Death(name)
        if kind == 'down':
            self.down = True   # The database stays unreachable until the end of this pass.
        if kind == 'error' or (self.down and name.startswith('db')):
            raise Outage(name)

    @contextmanager
    def wired(self):
        def before(session):
            self.hit('db:commit:before')

        def after(session):
            self.hit('db:commit:after')   # Committed, and the program is told it failed (or dies).

        def sql(conn, cursor, statement, parameters, context, executemany):
            self.hit('db:' + statement.split(None, 1)[0].lower())
        event.listen(db.Session, 'before_commit', before)
        event.listen(db.Session, 'after_commit', after)
        event.listen(db.engine, 'before_cursor_execute', sql)
        try:
            yield self
        finally:
            event.remove(db.Session, 'before_commit', before)
            event.remove(db.Session, 'after_commit', after)
            event.remove(db.engine, 'before_cursor_execute', sql)


class DrillBroker:
    """The truth: every order and fill, kept across restarts. Reports may lag behind it."""

    def __init__(self, faults, *, rewrite_basket, rng):
        self.settings = type('S', (), {'account': ACCOUNT, 'environment': 'PROD'})()
        self.faults, self.rewrite, self.rng = faults, rewrite_basket, rng
        self.orders, self.now, self.lag, self.rival = [], None, timedelta(0), None
        self.seen, self.late = None, 0   # late: share of orders whose fills no same-day report shows
        self.own = {}             # symbol -> shares the owner held before, and buys or sells in the App
        self.app_sold = Counter()  # intent -> shares of it the owner sold in the App
        self.low_band = set()     # symbols whose range is under every buy price today
        self.reply = None         # next order's fate: None, 'lost' (reached, no answer), 'refused'
        self.numbers = 0

    # -- truth ------------------------------------------------------------
    def of(self, **want):
        return [o for o in self.orders if all(o[k] == v for k, v in want.items())]

    @staticmethod
    def filled(o):
        return sum(q for q, _, _ in o['fills'])

    def resting(self, o):
        return o['shares'] - self.filled(o) if o['status'] == OPEN and o['day'] == self.now.date() else 0

    def held(self, intent, hidden=lambda buy: False):
        """(shares, cost) one intent holds: average cost, day by day, the day's sells first; without
        the buys that are hidden."""
        shares, cost = 0, Decimal(0)
        for day in sorted({o['day'] for o in self.of(intent=intent)}):
            sold = sum(self.filled(o) for o in self.of(intent=intent, side='sell', day=day))
            if sold:
                cost -= cost * min(sold, shares) / shares if shares else 0
                shares -= sold
            for o in self.of(intent=intent, side='buy', day=day):
                if hidden(o):
                    continue
                shares += self.filled(o)
                cost += sum((q * p for q, p, _ in o['fills']), Decimal(0))
        gone = min(self.app_sold[intent], shares)
        return shares - gone, cost - (cost * gone / shares if shares else 0)

    def fill(self, o, shares):
        o['fills'].append((shares, o['price'], self.now))

    # -- what the program sees --------------------------------------------
    def watchlist(self, symbols):
        self.faults.hit('broker:quote')
        return {s: ({'limit_up': 40.0, 'limit_down': 30.0} if s.split('.')[0] in self.low_band else
                    {'limit_up': 70.0, 'limit_down': 45.0}) for s in symbols}, 0

    def order_trade_report(self):
        self.faults.hit('broker:report')
        # Late, but never back in time: a report already shown does not lose fills again.
        rows, trades = [], []
        seen = self.seen = max(self.seen or self.now - self.lag, self.now - self.lag)
        for o in self.of(day=self.now.date()):
            if o['at'] > seen:
                continue
            base = {'OrderNo': o['no'], 'CompanyNo': o['symbol'], 'Account': ACCOUNT, 'OrderType': 0,
                    'MarketNo': 'TWSE', 'BS': 'B' if o['side'] == 'buy' else 'S'}
            fills = [] if o['late'] else [f for f in o['fills'] if f[2] <= seen]
            rows.append({**base, 'TradeDate': {'ushtYear': o['day'].year, 'bytMon': o['day'].month, 'bytDay': o['day'].day},
                         'BasketNo': 'Y' * 20 + o['no'] if self.rewrite else o['request'],
                         'APCode': 0 if o['board'] == 'regular' else 4, 'Price': float(o['price']),
                         'OR_QTY': o['shares'], 'OkQty': sum(f[0] for f in fills),
                         'OrderStatus': o['status'] if (o['ended'] or o['at']) <= seen else OPEN})
            trades += [{**base, 'OkQty': q, 'OPrice': float(o['price']), 'SPrice': float(p), 'DateTime': t.isoformat()}
                       for q, p, t in fills]
        return {'StkOrderList': rows, 'StkTradeList': trades}

    def store_summary(self):
        self.faults.hit('broker:stock')
        rows = [{'StkCode': '0050', 'TradeKind': 0, 'TradingQty': 5, 'StockQty': 5, 'OddTradingQty': 5, 'LotSize': 1000}]
        for symbol in ('2330', '2317'):
            have = self.own.get(symbol, 0)
            for o in self.of(symbol=symbol):
                have += self.filled(o) if o['side'] == 'buy' and o['day'] < self.now.date() else 0
                have -= (o['shares'] if self.resting(o) else self.filled(o)) if o['side'] == 'sell' else 0
            if have > 0:
                rows.append({'StkCode': symbol, 'TradeKind': 0, 'TradingQty': have, 'StockQty': have,
                             'OddTradingQty': have, 'LotSize': 1000})
        return {'StkStoreList': rows}

    def unrealized_detail(self, symbol):
        """Lots still held, oldest sold first, today's sells included."""
        self.faults.hit('broker:lots')
        symbol, lots = symbol.split('.')[0], []
        for o in sorted(self.of(symbol=symbol, side='buy'), key=lambda o: o['day']):
            if o['day'] < self.now.date():
                lots += [[o['day'], q, p] for q, p, _ in o['fills']]
        sold = sum(self.filled(o) for o in self.of(symbol=symbol, side='sell')) - self.own.get(symbol, 0)
        for lot in lots:
            lot[1], sold = max(0, lot[1] - sold), max(0, sold - lot[1])
        return {'UnGainLossDetailList': [{'StkCode': symbol, 'TradeKind': 0, 'StockQty': q, 'Price': float(p),
                                          'TradeDate': f'{d:%Y/%m/%d}'} for d, q, p in lots if q]}

    def place_stock_order(self, request, *, limits, usage, instrument, trading_day, market='TW', original=None,
                          confirmed=frozenset(), guard=None):
        try:
            self.faults.hit('broker:order:before')
        except Outage:
            raise so.OrderNotSent('session_lost') from None
        if self.rival:               # Another executor takes over while this one waits for its turn.
            rival, self.rival = self.rival, None
            rival()
        try:
            allowed = guard()
        except Exception:
            raise so.OrderNotSent('guard_failed') from None
        if not allowed:
            raise so.OrderHalted()
        so.validate(request, limits=limits, usage=usage, now=self.now, account=ACCOUNT, instrument=instrument,
                    band=None if request.action == 'cancel' else so.PriceBand(
                        request.symbol, self.now.date(), Decimal(45), Decimal(70)),
                    trading_day=trading_day, original=original, production=True, confirmed=confirmed)
        fate, self.reply = self.reply, None
        if request.action == 'cancel':
            target = self.of(no=request.order_no)[0]
            if fate == 'refused':
                return ys.OrderOutcome('rejected', 'err_1', '')
            if self.resting(target):
                target.update(status=CANCELLED, ended=self.now)
        else:
            if fate == 'refused':
                self.check_new(request, {'refused': True})
                return ys.OrderOutcome('rejected', 'err_1', '')
            self.numbers += 1
            self.check_new(request, {'no': f'A{self.numbers:04d}'})
        try:
            self.faults.hit('broker:order:after')
        except Outage:
            fate = 'lost'            # The real provider answers "unknown" when the call itself fails.
        if self.late and request.action == 'new' and self.rng.random() < .3:
            self.fill(self.orders[-1], self.orders[-1]['shares'])   # Filled before any report shows it.
        if fate == 'lost':
            return ys.OrderOutcome('unknown', 'reply_failed')
        return ys.OrderOutcome('accepted', '', request.order_no if request.action == 'cancel' else self.orders[-1]['no'])

    # -- the rules, at the moment an order arrives --------------------------
    def check_new(self, r, extra):
        today = self.now.date()
        armed, self.faults.armed = self.faults.armed, False
        try:
            with db.Session() as s:
                row = s.get(ledger.LiveOrder, r.request_id)
                if row is None:
                    raise Violation('sent without a stored reservation')
                intent = s.get(ledger.LiveIntent, row.intent_id)
                asked, state, key = json.loads(intent.payload), intent.state, intent.id
                found = {tuple(x) for x in s.execute(select(ledger.LiveOrder.intent_id, ledger.LiveOrder.trade_date)
                         .where(ledger.LiveOrder.code == 'more_bought'))}   # One mark covers that day's buys.
            stopped = bool(db.get('trade:kill', False))
        finally:
            self.faults.armed = armed
        if stopped:
            raise Violation('new order after the stop switch')
        if state not in ('active', 'holding'):
            raise Violation(f'new order while {state}')
        if self.of(intent=key, side=r.side, board=r.board, day=today):
            raise Violation(f'same {r.side} sent twice in one day')
        o = dict(request=r.request_id, intent=key, symbol=r.symbol, side=r.side, board=r.board, shares=r.shares,
                 price=r.price, day=today, at=self.now, status=OPEN, ended=None, fills=[], no='',
                 late=self.rng.random() < self.late)
        o.update({k: v for k, v in extra.items() if k == 'no'})
        if extra.get('refused'):
            o['status'], o['ended'] = 10, self.now
        self.orders.append(o)
        for other in self.of(symbol=r.symbol, board=r.board, day=today):
            if other['side'] != r.side and self.resting(other) and (
                    other['price'] <= r.price if r.side == 'buy' else other['price'] >= r.price):
                raise Violation('would trade with itself')
        if r.side == 'sell':
            before = sum(self.filled(b) for b in self.of(intent=key, side='buy') if b['day'] < today)
            out = sum(self.filled(s) + self.resting(s) for s in self.of(intent=key, side='sell'))
            if out > before:
                raise Violation('sells more than bought on earlier days')
            if r.price < Decimal(asked['sell_price']):
                raise Violation('sells under the set price')
            return
        leg = sum(x['shares'] for x in asked['legs'] if x['board'] == r.board)
        if sum(self.filled(b) + self.resting(b) for b in self.of(intent=key, side='buy', board=r.board)) > leg:
            raise Violation('buys more than confirmed')
        if r.price != Decimal(asked['buy_price']):
            raise Violation('buys at another price')
        buys = self.of(side='buy', day=today)
        if len(buys) > MAX_COUNT or sum(b['shares'] * b['price'] for b in buys) > MAX_DAY \
                or r.shares * r.price > MAX_ORDER:
            raise Violation('over a daily or single-order limit')
        # A fill no report ever showed is outside the cap until the next session finds it (known limit).
        def hidden(b):
            return b['late'] and (b['intent'], b['day'].isoformat()) not in found
        risk = sum((self.resting(b) * b['price'] for b in self.of(side='buy')), Decimal(0)) + sum(
            (self.held(i, hidden)[1] for i in {b['intent'] for b in self.orders}), Decimal(0))
        if risk > MAX_HOLD:
            raise Violation(f'over the total holding cap: {risk}')


def reset_ledger():
    with db.Session.begin() as s:
        for table in (ledger.LiveIntent, ledger.LiveOrder, ledger.LiveManifest, ledger.LiveOutbox, db.Lease):
            s.query(table).delete()
        s.query(db.Document).filter(db.Document.key.startswith('trade:')).delete()


class Episode:
    """A few sessions of one account. `calm`: no faults and no surprises, so nothing may freeze."""

    def __init__(self, seed, *, plan=None, calm=False, faults=None, days=3, single=False,
                 cancel=False, late=0):
        self.rng = random.Random(seed)
        r = self.rng
        # single: a calm market with one planned fault, which may freeze but must break no rule.
        self.calm, self.single, self.days = calm or single, single, DAYS[:days]
        self.cancel = cancel          # The owner takes the first order back on the first morning.
        if plan is None and not self.calm:
            plan = {r.randint(1, 3500): r.choice(('die', 'die', 'error', 'down')) for _ in range(r.randint(1, 8))}
        self.faults = faults or Faults(plan)
        self.broker = DrillBroker(self.faults, rewrite_basket=r.random() < .6, rng=r)
        self.broker.late = late
        self.pushed, self.stats, self.line_down, self.made = {}, Counter(), False, 0

    def executor(self):
        def push(owner, text, key):
            if self.line_down:
                raise Outage('line')
            self.pushed[key] = text
        ex = lx.Executor(self.broker, env=ENV, is_session=lambda d: d.weekday() < 5, notify_send=push,
                         clock=lambda: self.broker.now, max_holding=MAX_HOLD)
        ex.retry_wait = lambda seconds: None
        self.stats['runs'] += 1
        return ex

    @staticmethod
    def lapse():
        with db.Session.begin() as s:
            s.query(db.Lease).delete()

    def confirm(self, day):
        r = self.rng
        legs = r.choice(([('odd', r.randint(1, 900))], [('regular', 1000)], [('regular', 1000), ('odd', r.randint(1, 300))]))
        price = Decimal(r.choice((50, 52, 55)))
        shares = sum(n for _, n in legs)
        self.made += 1
        assert ledger.create_intent(KEY, f'{self.made:020x}', OWNER, {
            'version': 5, 'symbol': r.choice(('2330', '2317')), 'kind': 'STOCK', 'market': 'TW',
            'session': day.isoformat(), 'buy_price': f'{price:.2f}', 'sell_price': f'{price + r.choice((0, 3, 5)):.2f}',
            'shares': shares, 'notional': f'{price * shares:.2f}',
            'legs': [{'board': b, 'shares': n} for b, n in legs], 'sell_gain_pct': None,
            'max_notional': '100000.00', 'buy_rule': 'until_filled'})

    def world(self, local):
        """What happens outside the program between two passes."""
        r, b = self.rng, self.broker
        if '09:00' <= f'{local:%H:%M}' < '13:30':
            for o in b.orders:
                left = b.resting(o)
                if left and r.random() < .25:
                    b.fill(o, left if o['board'] == 'regular' or r.random() < .5 else r.randint(1, left))  # Whole lots.
        if self.cancel and f'{local:%H:%M}' == '09:10' and local.date() == self.days[0]:
            ledger.request_cancel(f'{1:020x}', OWNER)
        if self.calm:
            return
        b.lag = timedelta(minutes=r.choice((0, 0, 0, 1, 3)))
        self.line_down = r.random() < .1
        b.reply = r.choice((None,) * 12 + ('lost', 'refused'))
        if r.random() < .03:
            db.put('trade:kill', not db.get('trade:kill', False))
        if r.random() < .06 and self.made:
            ledger.request_cancel(f'{r.randint(1, self.made):020x}', OWNER)
        if r.random() < .06 and self.made < 5:
            self.confirm(local.date())
        for o in b.orders:
            if b.resting(o) and r.random() < .01:   # Deleted in the broker's App.
                o.update(status=CANCELLED, ended=b.now)
        if r.random() < .1:
            self.owner_tidies(local)
        if r.random() < .03:
            b.low_band = set() if b.low_band else {'2330'}
        if r.random() < .03 and self.ex is not None:
            when = b.now

            def rival():
                self.lapse()
                self.ex_rival = self.executor()
                self.ex_rival.step(when, when.timestamp())
            b.rival = rival

    def owner_tidies(self, local):
        """The owner sells an ended order's shares in the App, then releases it on LINE."""
        for row in ledger.owner_intents(OWNER):
            if row.state in ledger.FINAL_STATES and not self.broker.of(intent=row.id, day=local.date()):
                shares, _ = self.broker.held(row.id)
                symbol = json.loads(row.payload)['symbol']
                self.broker.app_sold[row.id] += shares
                self.broker.own[symbol] = self.broker.own.get(symbol, 0) - shares
                if self.rng.random() < .7:
                    with patch.dict('os.environ', ENV), patch('app.services.freshness.local_now', lambda: local):
                        reply = commands.respond(OWNER, f'確認釋放 {row.id}')['text']
                    self.stats['released'] += reply.startswith('已釋放')

    def step(self, local):
        """One pass; a run that dies or gives up is started again (trade-wake), with a new lease."""
        self.broker.now = local
        self.world(local)
        for attempt in range(4):
            if self.ex is None:
                self.lapse()
                self.ex = self.executor()
            self.faults.armed, self.faults.down = True, False
            try:
                self.ex.step(local, local.timestamp())
                return
            except (Death, Outage, lx.Halt, so.OrderRejected, ys.SparkError) as exc:
                self.stats['restart' if isinstance(exc, Death) else 'error'] += 1
                if isinstance(exc, (Death, lx.Halt)) or self.rng.random() < .3:
                    self.ex = None
            finally:
                self.faults.armed = False
                self.broker.rival = None
            local += timedelta(seconds=25)
            self.broker.now = local

    def run(self):
        ledger.use_key(KEY)
        reset_ledger()
        self.ex = None
        with self.faults.wired():
            for day in self.days:
                self.broker.own = dict(self.broker.own)
                if day == self.days[0]:
                    for _ in range(2):
                        self.confirm(day)
                self.ex = None
                skip = not self.calm and self.rng.random() < .06   # The program never ran after lunch.
                for clock in CLOCKS:
                    if skip and clock > '12':
                        break
                    h, m = map(int, clock.split(':'))
                    second = 0 if clock in ('14:15', '13:40') else self.rng.randint(1, 20)
                    self.step(datetime(day.year, day.month, day.day, h, m, second, tzinfo=TAIPEI))
                self.end_of_day(day, ran=not skip)
        return self

    def end_of_day(self, day, ran):
        problem, intents, rows = ledger.snapshot()
        if problem:
            raise Violation(f'ledger {problem}')
        with db.Session() as s:
            notes = {n.event_id: n.text for n in s.query(ledger.LiveOutbox)}
        told = {**notes, **self.pushed}
        for row in intents.values():
            shares = self.broker.held(row.id)[0] + self.broker.app_sold[row.id]
            if row.state == 'frozen':
                self.stats['frozen:' + row.reason] += 1
                if self.calm and not self.single:
                    raise Violation(f'froze without any fault: {row.reason}')
                if f'{row.id}:frozen' not in told and f'{row.id}:cancelled' not in told:
                    raise Violation(f'frozen without telling the owner: {row.reason}')
                continue
            sent = self.broker.of(intent=row.id, day=day)
            if row.state in ('done', 'cancelled') and sent and not any(
                    k in told for k in (f'{row.id}:close:{day.isoformat()}', f'{row.id}:cancelled')):
                raise Violation(f'{row.state} without telling the owner')
            settled = row.reconciled_through == day.isoformat() or row.state in ('done', 'cancelled')
            if settled and not any(o['late'] and o['fills'] for o in self.broker.of(intent=row.id)) and row.bought - row.sold != shares:
                raise Violation(f'ledger holds {row.bought - row.sold}, broker {shares}')
            if ran and sent and not settled:
                raise Violation('neither settled nor frozen after the close')
        for o in rows:
            final = {'rejected': ('rejected',), 'gave_up': ('not_sent', 'unknown')}.get(o.cancel_state)
            if final and not any(f'{o.request_id}:cancel_{word}' in told for word in final):
                raise Violation('failed cancel without telling the owner')
        for o in self.broker.of(day=day):   # Every order that reached the broker was announced somehow.
            if not any(k.startswith(o['request']) or (o['no'] and o['no'] in t) for k, t in told.items()):
                self.stats['silent'] += 1
                frozen = f'{o["intent"]}:frozen' in told
                if not frozen and ran:
                    raise Violation('order at the broker the owner was never told about')


def main(argv=None):
    import argparse
    from concurrent.futures import ProcessPoolExecutor
    from itertools import repeat
    p = argparse.ArgumentParser()
    p.add_argument('--seeds', type=int, default=200)
    p.add_argument('--start', type=int, default=0)
    p.add_argument('--jobs', type=int, default=4)
    p.add_argument('--late', type=float, default=0, help='share of orders whose fills are reported too late')
    p.add_argument('--sweep', help='SEED:KIND:PART/PARTS, one fault at every point of a calm episode')
    a = p.parse_args(argv)
    if a.sweep:
        return sweep(*re.fullmatch(r'(\d+):(\w+):(\d+)/(\d+)', a.sweep).groups())
    size = 25
    chunks = [range(i, min(i + size, a.start + a.seeds)) for i in range(a.start, a.start + a.seeds, size)]
    stats, bad = Counter(), {}
    with ProcessPoolExecutor(a.jobs, initializer=_own_database) as pool:
        for s, b in pool.map(_many, chunks, repeat(a.late)):
            stats += s
            for k, v in b.items():
                bad.setdefault(k, []).extend(v)
    print(json.dumps({'episodes': a.seeds, 'stats': dict(sorted(stats.items())),
                      'violations': {k: [len(v), v[:6]] for k, v in bad.items()}}, ensure_ascii=False, indent=1))
    return 1 if bad else 0


def sweep(seed, kind, part, parts):
    _own_database()
    seed, part, parts = int(seed), int(part), int(parts)
    total = Episode(seed, calm=True, days=2, cancel=True).run().faults.n
    ends, bad = Counter(), {}
    for n in range(1 + part, total + 1, parts):
        e = Episode(seed, faults=Faults({n: kind}), days=2, single=True, cancel=True)
        try:
            e.run()
            if not e.faults.fired:   # Same seed, same steps: point n must exist.
                raise RuntimeError('the planned fault never fired')
            ends.update(k for k in e.stats if k.startswith('frozen'))
            ends['clean'] += not any(k.startswith('frozen') for k in e.stats)
        except (Violation, Exception) as exc:
            bad.setdefault(f'{type(exc).__name__}: {exc}', []).append((n, e.faults.fired))
    print(json.dumps({'sweep': [seed, kind, part, parts], 'points': total, 'ends': ends,
                      'violations': {k: [len(v), v[:4]] for k, v in bad.items()}}, ensure_ascii=False))
    return 1 if bad else 0


def _own_database(url=''):
    """A throwaway database per process: SQLite in a temporary file, or a local test PostgreSQL."""
    import tempfile
    from sqlalchemy import create_engine
    if url:
        engine = create_engine(url)
        assert engine.url.host in ('localhost', '127.0.0.1') and 'drill' in engine.url.database
    else:
        engine = create_engine('sqlite:///' + tempfile.mktemp(suffix='.db'), connect_args={'check_same_thread': False})
        event.listen(engine, 'connect', lambda c, _: c.execute('PRAGMA synchronous=OFF'))
    db.engine = engine
    db.Session.configure(bind=engine)
    if hasattr(db, 'ReadSession'):
        db.ReadSession = db.read_sessionmaker(engine)
    db.Base.metadata.create_all(engine)


def _many(seeds, late):
    stats, bad = Counter(), {}
    for seed in seeds:
        e = Episode(seed, late=late)
        try:
            e.run()
        except Violation as exc:
            bad.setdefault(re.sub(r'\d+(\.\d+)?', 'N', str(exc)), []).append(seed)
        except Exception as exc:
            bad.setdefault(f'crash {type(exc).__name__}: {str(exc)[:80]}', []).append(seed)
        stats += e.stats
        stats['orders'] += len(e.broker.orders)
        stats['late'] += sum(o['late'] and bool(o['fills']) for o in e.broker.orders)
        stats['faults'] += len(e.faults.fired)
        for f in e.faults.fired:
            stats['fired:' + f.split('@')[0]] += 1
        stats['points'] += e.faults.n
    return stats, bad


if __name__ == '__main__':
    import tests.conftest  # noqa: F401  Same isolation as pytest: no production settings, no internet.
    raise SystemExit(main())
