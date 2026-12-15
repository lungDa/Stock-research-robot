"""Manual Yuanta SPARK connectivity check (read-only, writes nothing).

Logs in once, runs a few registered queries and prints one JSON line that
contains only states, error codes and row counts: never account numbers,
names, balances or positions. SDK console output is discarded and its log
folder is deleted afterwards, because the repository and its Actions logs are
public.

Usage: python -m jobs.spark_probe [--account-queries]
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta

from app.providers import yuanta_spark as ys

PROBE_SYMBOL = "2330.TW"
ACCOUNT_CHECKS = ("user_permission", "store_summary", "order_trade_report", "transaction_outlay")


def silence_process():
    """Point fd 1/2 at /dev/null for the rest of the process.

    SDK background threads and exit handlers may still print after the probe
    finishes, so output is never restored. Returns a private fd for the result.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    result_fd = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)
    os.close(null)
    return result_fd


def run_checks(session, *, account_queries, today):
    checks = {}
    bars, rejected = session.kline(PROBE_SYMBOL, "1d", today - timedelta(days=14), today)
    checks["kline"] = {"ok": bool(bars), "bars": len(bars), "rejected": rejected,
                       "latest_date": bars[-1]["time"] if bars else None}
    quotes, rejected = session.watchlist([PROBE_SYMBOL])
    checks["watchlist"] = {"ok": PROBE_SYMBOL in quotes, "rows": len(quotes), "rejected": rejected}
    if account_queries:
        for name in ACCOUNT_CHECKS if session.settings.kind == "stock" else ("user_permission",):
            try:
                checks[name] = {"ok": True, **ys.shape(getattr(session, name)())}
            except ys.SparkError as exc:
                checks[name] = {"ok": False, "error": exc.code}
                break  # The session is closed after a failed query.
    return checks


def probe(env=None, *, account_queries=False, session_factory=ys.SparkSession, today=None):
    env = os.environ if env is None else env
    if env.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        return {"state": "refused", "error": "rerun_not_allowed"}
    log_dir = tempfile.mkdtemp(prefix="spark-log-")
    result = {"state": "failed", "connected": False, "authenticated": False}
    session = None
    failures = []
    try:
        with ys.pfx_from_env(env, failures) as pfx:
            settings = ys.SparkSettings.from_env(env, pfx_path=pfx)
            result["environment"] = settings.environment
            session = session_factory(settings, log_dir=log_dir)
            with session:
                result.update(connected=True, authenticated=True)
                result["checks"] = run_checks(session, account_queries=account_queries,
                                               today=today or datetime.now(ys.TAIPEI).date())
        checks = result["checks"].values()
        result["state"] = "ok" if all(item.get("ok") for item in checks) else "partial"
    except ys.SparkError as exc:
        result["error"] = exc.code
    except Exception as exc:  # Only the type: SDK exception text may hold account data.
        result["error"] = type(exc).__name__
    finally:
        if session is not None and getattr(session, "connected_once", False):
            result["connected"] = True
        if result["state"] != "ok":
            # Only error tags and exception type names; see ys.sdk_log_summary.
            summary = ys.sdk_log_summary(log_dir)
            if summary:
                result["sdk_log"] = summary
        failures += list(getattr(session, "cleanup_failures", []) or [])
        try:
            shutil.rmtree(log_dir)
        except FileNotFoundError:
            pass
        except OSError:
            failures.append("log_dir")
        if failures:
            result["cleanup_failed"] = sorted(set(failures))
            if result["state"] == "ok":
                result["state"] = "partial"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-queries", action="store_true")
    args = parser.parse_args()
    result_fd = silence_process()
    try:
        result = probe(account_queries=args.account_queries)
    except Exception as exc:  # Never print SDK exception text.
        result = {"state": "failed", "error": type(exc).__name__}
    os.write(result_fd, (json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n").encode())
    os.close(result_fd)
    # Skip interpreter/SDK shutdown hooks that could print after the result.
    os._exit(0 if result.get("state") == "ok" else 1)


if __name__ == "__main__":
    main()
