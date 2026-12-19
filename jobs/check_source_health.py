"""Warn in the Actions log about external data sources that keep failing.

Prints one GitHub ``::warning::`` line per source with a fixed reason code and
a summary line with counts. Source names are fixed identifiers (no URLs, no
data). A degraded source does not fail the run: jobs keep their fallbacks.
Exit 1 only when the health records themselves cannot be read.
Usage: python -m jobs.check_source_health
"""
from app.services import source_health


def main():
    try:
        found = source_health.problems()
    except Exception as exc:
        print({"status": "error", "error": type(exc).__name__})
        raise SystemExit(1) from None
    for name, reason in found:
        print(f"::warning title=外部資料來源::{name} {reason}")
    print({"status": "ok" if not found else "degraded", "problems": len(found)})


if __name__ == "__main__":
    main()
