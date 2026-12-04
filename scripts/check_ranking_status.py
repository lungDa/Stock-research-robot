"""股海燈塔：查詢早、晚報排行狀態（唯讀）。"""
import argparse
import getpass
import json
import os
import re
import sys
import warnings
from datetime import date, datetime, time, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://stock-research-robot.onrender.com"
TAIPEI = timezone(timedelta(hours=8), "台北")
SLOTS = {"morning": "早報", "evening": "晚報"}
DUE_TIMES = {"morning": time(11, 30), "evening": time(19, 30)}
SOURCES = {"github": "GitHub", "http_scheduler": "API 排程"}
STATES = {
    "not_recorded": "沒有 API 排程紀錄",
    "queued": "等待執行", "running": "執行中", "expired": "超時未執行",
    "failed": "執行失敗", "attempt_finished": "本次執行結束",
}
OUTCOMES = {
    "top10_api_accepted": "LINE 已受理 Top 10",
    "no_top10_message_accepted": "未記錄 Top 10 受理",
    "already_sent": "先前已處理",
    "outside_send_window": "不在發送時段",
    "closed": "休市", "no_subscribers": "無啟用訂閱",
    "failed": "執行失敗", "expired_before_start": "超時未開始",
}
MAX_BYTES = 16_384
TIMEOUT_SECONDS = 65


class StatusError(Exception):
    """A fixed, safe message suitable for display."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward Authorization, even to another URL on the same host.
        return None


def _day(raw):
    try:
        if len(raw) == 10 and date.fromisoformat(raw).isoformat() == raw:
            return raw
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("日期格式須為 YYYY-MM-DD")


def _query(slot, day, token, opener):
    if slot not in SLOTS:
        raise StatusError("不支援的查詢時段")
    url = f"{ORIGIN}/internal/scheduled-reports/{slot}/status?" + urlencode({"day": day})
    req = Request(url, method="GET", headers={
        "Authorization": "Bearer " + token, "Accept": "application/json", "Cache-Control": "no-store",
    })
    error = None
    try:
        with opener.open(req, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise StatusError("查詢收到非預期的 HTTP 回應")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise StatusError("查詢回應太大")
        data = json.loads(raw)
    except HTTPError as exc:
        if 300 <= exc.code < 400:
            error = "已拒絕轉址，沒有轉送憑證"
        else:
            error = {
                401: "唯讀憑證不正確（401）",
                503: "查詢暫不可用；請確認後端狀態與唯讀設定（503）",
            }.get(exc.code, f"查詢失敗（HTTP {exc.code}）")
        exc.close()
    except (UnicodeError, ValueError, RecursionError):
        error = "查詢回應不是可讀的狀態資料"
    except (OSError, HTTPException):
        error = "連線失敗或逾時"
    if error:
        raise StatusError(error)
    if (not isinstance(data, dict) or data.get("slot") != slot or data.get("date") != day
            or not isinstance(data.get("state"), str)):
        raise StatusError("查詢回應不符合指定日期或時段")
    return data


def _taipei_timestamp(raw):
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return when.astimezone(TAIPEI) if when.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _marker_details(marker):
    if marker is None:
        return None
    if not isinstance(marker, dict):
        raise StatusError("首次受理紀錄格式有誤")
    source, count, raw = (marker.get(key) for key in ("source", "messages_in_attempt", "recorded_at"))
    if (not isinstance(source, str) or source not in SOURCES or type(count) is not int or count < 1
            or not isinstance(raw, str) or len(raw) > 40):
        raise StatusError("首次受理紀錄格式有誤")
    local = _taipei_timestamp(raw)
    if local is None:
        raise StatusError("首次受理紀錄時間有誤")
    return local, SOURCES[source], count


def _timing_text(slot, day, recorded_at):
    due_time = DUE_TIMES[slot]
    reference = f"相對預定 {due_time:%H:%M}（台北）"
    scheduled_at = datetime.combine(date.fromisoformat(day), due_time, tzinfo=TAIPEI)
    if recorded_at.date() != scheduled_at.date():
        return f"{reference}：紀錄日期不同，不判定時間差"
    delta = (recorded_at - scheduled_at).total_seconds()
    if delta == 0:
        return f"{reference}：同一時間"
    direction = "晚" if delta > 0 else "早"
    seconds = int(abs(delta))
    if seconds == 0:
        return f"{reference}：{direction}不到 1 秒"
    minutes, remainder = divmod(seconds, 60)
    duration = f"{minutes} 分 {remainder} 秒" if minutes else f"{remainder} 秒"
    return f"{reference}：{direction} {duration}"


def _format(slot, day, data):
    state = STATES.get(data["state"], "狀態未確認")
    code = data.get("outcome")
    outcome = OUTCOMES.get(code) if isinstance(code, str) else None
    marker = _marker_details(data.get("first_top10_acceptance"))
    prefix = f"{day} {SLOTS[slot]}｜API 排程：{state}"
    lines = [f"{prefix}（{outcome}）" if outcome else prefix]
    github = data.get("github_latest")
    if isinstance(github, dict):
        code = github.get("outcome")
        description = OUTCOMES.get(code, "狀態未確認") if isinstance(code, str) else "狀態未確認"
        counts = github.get("top10_messages_accepted")
        detail = f"｜本次確認 {counts} 則 Top 10" if type(counts) is int and counts > 0 else ""
        build_failed = github.get("four_build_failed")
        if type(build_failed) is int and build_failed > 0:
            detail += f"｜四模式建置失敗 {build_failed} 項"
        ended = _taipei_timestamp(github.get("finished_at"))
        when = f"｜{ended:%Y-%m-%d %H:%M:%S}（台北）" if ended is not None else ""
        lines.append(f"  GitHub 最近一次排名：{description}{detail}{when}")
    if marker:
        recorded_at, source, count = marker
        lines.append(f"  首次記錄 LINE 受理：{recorded_at:%Y-%m-%d %H:%M:%S}（台北）｜{source}｜{count} 則"
                     "（不代表手機收到或已讀）")
        lines.append("  " + _timing_text(slot, day, recorded_at))
    else:
        lines.append("  沒有首次受理紀錄，不代表未發送。")
    return "\n".join(lines)


def _read_token():
    token = os.environ.get("REPORT_STATUS_TOKEN", "")
    if not token and sys.stdin.isatty():
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("請輸入 Render 唯讀憑證（不顯示）：")
        except (getpass.GetPassWarning, EOFError, KeyboardInterrupt, OSError):
            token = ""
    if not re.fullmatch(r"[!-~]{32,512}", token):
        raise StatusError("需要有效的 REPORT_STATUS_TOKEN；請用隱藏提示或安全的環境變數提供。")
    return token


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slot", choices=("both", *SLOTS), default="both", help="預設查早報和晚報")
    parser.add_argument("--day", type=_day, help="YYYY-MM-DD；預設台北今天")
    args = parser.parse_args(argv)
    day = args.day or datetime.now(TAIPEI).date().isoformat()
    try:
        token = _read_token()
    except StatusError as exc:
        print(exc, file=sys.stderr)
        return 2
    opener = build_opener(NoRedirect())
    exit_code = 0
    for slot in SLOTS if args.slot == "both" else (args.slot,):
        try:
            print(_format(slot, day, _query(slot, day, token, opener)))
        except StatusError as exc:
            print(f"{day} {SLOTS[slot]}｜{exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
