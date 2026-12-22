"""Render's free plan sleeps the web service; every cold start imports app.api.server before
/health can answer. yfinance and pandas were about half of that import, so they load on first use."""
import subprocess
import sys


def test_web_server_import_does_not_load_yfinance_or_pandas():
    code = ("import sys, app.api.server; "
            "print(','.join(m for m in ('yfinance', 'pandas') if m in sys.modules))")
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ''


def test_market_module_still_exposes_yf_and_pd_for_callers():
    from app.providers import market
    import pandas
    import yfinance
    assert market.yf is yfinance and market.pd is pandas
