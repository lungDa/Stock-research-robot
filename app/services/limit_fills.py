"""Could a simulated order fill at the open? Taiwan's ±10% daily limit on raw prices.

An open exactly at limit-up means buyers queue with no sellers, so a simulated buy does not
fill; an open at limit-down does the same to a sell. Both are conservative: a queued order may
still fill later in the day, which daily opens cannot show. Uses only the previous session's
close (or that day's corporate-action reference price) and the open itself: nothing later.
"""
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from app.trading.sizing import tick_for

LIMIT_RATE = Decimal('0.10')
OPEN, UP, DOWN, UNKNOWN = 'open', 'up', 'down', 'unknown'
STATES = frozenset({OPEN, UP, DOWN, UNKNOWN})
CENT = Decimal('0.01')


def limit_prices(reference, asset_type, day):
    """(limit-down, limit-up) on the tick grid of each target price."""
    reference = Decimal(str(reference))   # Full precision: rounding it first can move the limit a tick.
    if not reference.is_finite() or reference <= 0:
        raise ValueError('invalid reference price')

    def grid(value, rounding):
        tick = tick_for(value, asset_type, day)
        return (value / tick).to_integral_value(rounding=rounding) * tick
    return (grid(reference * (1 - LIMIT_RATE), ROUND_CEILING),
            grid(reference * (1 + LIMIT_RATE), ROUND_FLOOR))


def opening_states(days, raw_rows, events, asset_type):
    """One state per exchange session in `days` (every session, in order).

    unknown = cannot be judged: no open that day, no row on the session just before it, or an
    open outside the band. The last covers instruments without a 10% limit (newly listed, foreign
    or leveraged ETFs) as well as wrong data; the archive cannot tell them apart.
    """
    raw = {row['date']: row for row in raw_rows}
    references = {event['date']: event['after'] for event in events}
    states, previous = [], None
    for day in days:
        row = raw.get(day) or {}
        states.append(_state(row.get('open'), references.get(day, previous), asset_type, day))
        previous = row.get('close')
    return states


def _state(opening, reference, asset_type, day):
    if opening is None or reference is None:
        return UNKNOWN
    try:
        opening = Decimal(str(opening)).quantize(CENT)
        down, up = limit_prices(reference, asset_type, date.fromisoformat(day))
    except (InvalidOperation, ValueError):
        return UNKNOWN
    if not opening.is_finite() or not down <= opening <= up or down >= up:
        return UNKNOWN
    return UP if opening == up else DOWN if opening == down else OPEN


def without_limits(states):
    """The control run: the same sessions and gaps, with limit-locked opens treated as fillable."""
    return [OPEN if state in (UP, DOWN) else state for state in states]
