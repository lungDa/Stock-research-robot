"""One place for this system's FinMind request budget (quality item 07).

Measured 2026-12-31 (jobs/finmind_quota, run 52920806427): the token allows 600 requests per
hour (FinMind user_info api_request_limit; FinMind documents the limit as hourly), while this
system capped itself at 100 a day and had used 88 by 15:00. New caps keep well under half of
the provider's hour even if a whole day's budget were spent in one hour:

- DAILY: shared by every job and the API, per Taipei day.
- BACKGROUND: what background loops may use of DAILY (Daily scan and on-demand keep the rest).
- DEFENSIVE: the defensive-history share of DAILY.
- HOURLY: every FinMind request also takes one slot of the current Taipei hour.
- ETF_DIVIDENDS: ETF distributions (jobs/refresh_etf_dividends), a part of BACKGROUND that
  never eats into defensive-history's unused share or FOREGROUND.
"""
DAILY = 300
BACKGROUND = 240
DEFENSIVE = 120
HOURLY = 280
ETF_DIVIDENDS = 60
FOREGROUND = DAILY - BACKGROUND   # Daily scan, LINE and on-demand lookups keep at least this.


def hourly_slot():
    """Reserve one request in the current Taipei hour; False when the hour is used up."""
    from app.db import reserve_budget
    from app.services.freshness import local_now
    return reserve_budget('finmind:hour:' + local_now().strftime('%Y-%m-%dT%H'), HOURLY)
