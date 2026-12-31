"""One definition of the latest usable fiscal year, shared by ratings and data coverage.

Taiwan annual statements are due 03-31 and dividends are resolved by the AGM (06-30). Until the
dates below (the due date plus time for the free sources to carry the figures) a missing previous
year is "not published yet", so the whole window ends one year earlier. After them it is missing.
"""
from datetime import date

DEADLINES = {'financial': (4, 30), 'dividend': (7, 31)}


def publication_deadline(kind, year):
    """Last day on which fiscal `year` may still be unpublished."""
    return date(year + 1, *DEADLINES[kind])


def window_end(kind, today, published):
    """Newest fiscal year to use on `today`; `published`: today.year-1 is already available."""
    last = today.year - 1
    return last if published or today > publication_deadline(kind, last) else last - 1
