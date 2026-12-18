"""Official Taiwan company disclosures: material news and insider transfer filings.

Ideas adapted from Jakeschincariol/day-trader-skill (MIT) trader-news and
trader-pelosi, rewritten for TWSE/TPEx OpenAPI daily reports:
  material  上市 t187ap04_L / 上櫃 mopsfin_t187ap04_O  (每日重大訊息)
  insider   上市 t187ap12_L / 上櫃 mopsfin_t187ap12_O  (內部人持股轉讓事前申報)
An insider filing is a plan to transfer, not a completed sale.
Events are stored once per (kind, event_key) and re-sent only when the content
revision changes. LINE delivery rows are unique per user and revision.
"""
import hashlib
import json
import re
import time
import unicodedata
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, Index, select
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, Session, get, put
from app.providers.taiwan_official import trading_date

TW = "https://openapi.twse.com.tw/v1/opendata/"
OTC = "https://www.tpex.org.tw/openapi/v1/"
FEEDS = {
    ("material", "TW"): TW + "t187ap04_L",
    ("material", "TWO"): OTC + "mopsfin_t187ap04_O",
    ("insider", "TW"): TW + "t187ap12_L",
    ("insider", "TWO"): OTC + "mopsfin_t187ap12_O",
}
MAX_BYTES = 4 * 1048576
CLASSIFIER_VERSION = 1
# Ordered (tag, keywords). A notice can carry several tags.
TAGS = (
    ("財報", ("財務報告", "財報", "自結", "營收", "損益", "每股盈餘")),
    ("股利", ("股利", "配息", "除息", "除權", "盈餘分配", "現金股息")),
    ("併購", ("合併", "收購", "分割", "股份轉換", "公開收購", "併購")),
    ("庫藏股", ("庫藏股", "買回本公司股份")),
    ("澄清", ("澄清", "媒體報導", "說明媒體")),
    ("董事會", ("董事會", "董事長", "總經理", "董事", "監察人")),
    ("增減資", ("增資", "減資", "私募", "可轉換公司債", "轉換公司債", "公司債")),
    ("重大投資", ("取得或處分", "資本支出", "投資", "處分")),
    ("訴訟", ("訴訟", "判決", "仲裁", "裁罰", "罰鍰")),
    ("停復牌", ("暫停交易", "恢復交易", "停止買賣", "終止上市", "終止上櫃")),
)


def _utcnow():
    return datetime.now(timezone.utc)


class DisclosureEvent(Base):
    __tablename__ = "disclosure_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    market: Mapped[str] = mapped_column(String(4), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    event_key: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[str] = mapped_column(String(64), nullable=False)
    published: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    baseline: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("kind", "event_key"),
                      Index("ix_disclosure_kind_symbol_published", "kind", "symbol", "published"),)


class DisclosureDelivery(Base):
    __tablename__ = "disclosure_deliveries"
    id: Mapped[int] = mapped_column(primary_key=True)
    user: Mapped[str] = mapped_column(String(100), nullable=False)
    event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # pending -> sent | failed | superseded (newer revision queued) | expired | dropped (unsubscribed)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    batch: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("user", "event_id", "revision"),
                      Index("ix_disclosure_delivery_status", "status", "user"),)


def _norm(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _pick(row, *names):
    for name in names:
        for key in (name, name + " "):
            if key in row and _norm(row[key]):
                return _norm(row[key])
    return ""


def _hash(*parts):
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _date(value):
    try:
        return trading_date(value)
    except (ValueError, TypeError):
        return ""


def _clock(value):
    """HH:MM:SS from MOPS times such as 70003 (07:00:03) or 143000."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits or len(digits) > 6:
        return ""
    digits = digits.zfill(6)
    hh, mm, ss = int(digits[:2]), int(digits[2:4]), int(digits[4:])
    return f"{hh:02d}:{mm:02d}:{ss:02d}" if hh < 24 and mm < 60 and ss < 60 else ""


def tags_for(subject, clause=""):
    text = subject + " " + clause
    found = [tag for tag, words in TAGS if any(w in text for w in words)]
    return found or ["其他"]


def parse_material(row, market):
    code = _pick(row, "公司代號", "SecuritiesCompanyCode")
    subject = _pick(row, "主旨")
    day = _date(_pick(row, "發言日期"))
    if not re.fullmatch(r"[0-9]{4,6}[A-Z]?", code) or not subject or not day:
        return None
    at_full = _clock(_pick(row, "發言時間"))
    at = at_full[:5]
    clause = _pick(row, "符合條款")
    body = _pick(row, "說明")
    symbol = f"{code}.{market}"
    return {"kind": "material", "market": market, "symbol": symbol,
            "name": _pick(row, "公司名稱", "CompanyName"),
            "event_key": _hash("material", market, code, day, at_full, subject),
            "revision": _hash(clause, _date(_pick(row, "事實發生日")), body),
            "published": f"{day} {at}".strip(), "subject": subject, "clause": clause,
            "fact_date": _date(_pick(row, "事實發生日")), "summary": body[:300],
            "tags": tags_for(subject, clause), "classifier": CLASSIFIER_VERSION}


def _period(value):
    parts = [p for p in re.split(r"[~～-]", value) if p.strip()]
    dates = [_date(p.strip()) for p in parts]
    return "～".join(dates) if len(dates) == 2 and all(dates) else value


def _shares(value):
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits) if digits else None


def parse_insider(row, market):
    code = _pick(row, "公司代號", "SecuritiesCompanyCode")
    day = _date(_pick(row, "出表日期", "Date"))
    if not re.fullmatch(r"[0-9]{4,6}[A-Z]?", code) or not day:
        return None
    role = _pick(row, "申報人身分", "申請人身分")
    person = _pick(row, "姓名")
    method = _pick(row, "預定轉讓方式及股數-轉讓方式")
    planned = _shares(_pick(row, "預定轉讓方式及股數-轉讓股數", "預定轉讓總股數-自有持股"))
    period = _period(_pick(row, "有效轉讓期間"))
    holding = _shares(_pick(row, "目前持有股數-自有持股"))
    after = _shares(_pick(row, "預定轉讓後持股-自有持股"))
    trust = _shares(_pick(row, "預定轉讓總股數-保留運用決定權信託股數"))
    if planned is None:
        return None
    transferee = _pick(row, "受讓人")
    # One gift filing can list several transferees with the same shares and period; without the
    # transferee they shared a key and flipped its revision every run (a "revised" push each time).
    # Rows without a transferee keep their old key, so stored events are not re-sent.
    key = ("insider", market, code, day, role, person, method, str(planned), period)
    event = {"kind": "insider", "market": market, "symbol": f"{code}.{market}",
            "name": _pick(row, "公司名稱", "CompanyName"),
            "event_key": _hash(*key, transferee) if transferee else _hash(*key),
            "revision": _hash(str(holding), str(after), str(trust), transferee),
            "published": day, "role": role, "person": person, "method": method,
            "planned_shares": planned, "trust_shares": trust, "holding_shares": holding,
            "after_shares": after, "period": period, "transferee": _pick(row, "受讓人"),
            "daily_max": _shares(_pick(row, "每日於盤中交易最大得轉讓股數"))}
    if transferee:
        event["legacy_key"] = _hash(*key)  # Key used before 2026-12-18: such events were already sent.
    return event


PARSERS = {"material": parse_material, "insider": parse_insider}


PLACEHOLDER_KEYS = {"material": ("Date", "SecuritiesCompanyCode", "發言日期", "主旨"),
                    "insider": ("Date", "SecuritiesCompanyCode", "姓名", "預定轉讓方式及股數-轉讓股數")}


# TPEx often takes more than 2 s to send its first byte to GitHub's US runners, so a short read
# timeout failed most runs. Network errors and 5xx/429 are retried; a bad body is not.
LOAD_SECONDS = 45
LOAD_TIMEOUT = (5, 20)
RETRY_DELAYS = (3, 10)


def _retryable(exc):
    import requests
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(exc, requests.HTTPError) and status is not None and (status >= 500 or status == 429)


def _load(url, *, fetch=None, sleep=time.sleep):
    """Whole-document JSON with a size cap: a truncated body fails to parse instead of looking empty."""
    if fetch is None:
        from app.providers.bounded_http import fetch_json as fetch
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return fetch(url, max_bytes=MAX_BYTES, seconds=LOAD_SECONDS, socket_timeout=LOAD_TIMEOUT)
        except Exception as exc:
            if attempt == len(RETRY_DELAYS) or not _retryable(exc):
                raise
            sleep(RETRY_DELAYS[attempt])


def _is_placeholder(rows, kind):
    """TPEx answers 'no filings today' with one row whose values are all blank except the date."""
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    row = rows[0]
    keys_present = all(k in row for k in PLACEHOLDER_KEYS[kind])
    blank = all(not _norm(v) for k, v in row.items() if k not in ("Date", "出表日期"))
    return keys_present and blank


def fetch(kind, market, loader=None):
    """Return (parsed events, complete). Raises on truncation or a changed format."""
    payload = (loader or _load)(FEEDS[(kind, market)])
    rows = payload.get("records") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError(f"{kind}/{market} 不是 JSON 陣列")
    if isinstance(payload, dict) and payload.get("complete") is False:
        return [e for e in (PARSERS[kind](r, market) for r in rows if isinstance(r, dict)) if e], False
    if not rows or _is_placeholder(rows, kind):
        return [], True
    events = [e for e in (PARSERS[kind](r, market) for r in rows if isinstance(r, dict)) if e]
    malformed = len(rows) - len(events)
    if not events or malformed > len(rows) // 10:
        raise ValueError(f"{kind}/{market} 欄位格式異常：{malformed}/{len(rows)} 筆無法解析")
    return events, True


def ingest(events, recipients=None, *, baseline=False):
    """Store new events and new revisions and queue their deliveries in ONE transaction.

    recipients: {user: set(symbols)}. A crash can no longer leave an event
    stored but never queued. Returns the ids of events that were new or revised.
    """
    recipients = recipients or {}
    fresh = []
    # Two rows with one key in the same answer would overwrite each other's revision on every run.
    # Keep the same one whatever the row order (highest revision), so it cannot flip between runs.
    events = list({e["event_key"]: e for e in sorted(events, key=lambda e: e["revision"])}.values())
    with Session.begin() as s:
        for e in events:
            row = s.scalar(select(DisclosureEvent).where(DisclosureEvent.kind == e["kind"],
                                                         DisclosureEvent.event_key == e["event_key"]))
            quiet = baseline
            if row is None and e.get("legacy_key"):
                legacy = s.scalar(select(DisclosureEvent.payload).where(
                    DisclosureEvent.kind == e["kind"], DisclosureEvent.event_key == e["legacy_key"]))
                # Stored (and sent) under the old key for this very transferee: move it over silently.
                # Another transferee of the same filing is still a new event.
                quiet = quiet or (legacy is not None and json.loads(legacy).get("transferee") == e["transferee"])
            if row is None:
                # The worker lease makes this the only writer; a duplicate key would abort the
                # whole batch (retried next run) rather than half-commit it.
                row = DisclosureEvent(kind=e["kind"], market=e["market"], symbol=e["symbol"],
                                      event_key=e["event_key"], revision=e["revision"],
                                      published=e["published"], payload=json.dumps(e, ensure_ascii=False),
                                      baseline=int(quiet))
                s.add(row)
                s.flush()
                payload = e
            elif row.revision != e["revision"]:
                payload = {**e, "revised": True}
                row.revision = e["revision"]
                row.payload = json.dumps(payload, ensure_ascii=False)
                row.updated_at = _utcnow()
            else:
                continue
            if quiet:
                continue
            fresh.append(row.id)
            text = format_event(payload)
            for user, symbols in recipients.items():
                if row.symbol not in symbols:
                    continue
                # An unsent older revision is replaced, so one push never carries both.
                for old in s.scalars(select(DisclosureDelivery).where(
                        DisclosureDelivery.user == user, DisclosureDelivery.event_id == row.id,
                        DisclosureDelivery.status == "pending", DisclosureDelivery.batch.is_(None))).all():
                    old.status = "superseded"
                exists = s.scalar(select(DisclosureDelivery.id).where(
                    DisclosureDelivery.user == user, DisclosureDelivery.event_id == row.id,
                    DisclosureDelivery.revision == row.revision))
                if exists is None:
                    s.add(DisclosureDelivery(user=user, event_id=row.id, revision=row.revision, text=text))
    return fresh


def _shares_text(n):
    if n is None:
        return "—"
    if n >= 1000 and n % 1000 == 0:
        return f"{n:,} 股（{n // 1000:,} 張）"
    return f"{n:,} 股"


def format_event(e):
    name = f"{e.get('name') or ''}（{e['symbol']}）"
    if e["kind"] == "material":
        lines = [f"{name}｜重大訊息{'（更正）' if e.get('revised') else ''}",
                 f"{e['published']}｜{'・'.join(e.get('tags', []))}", e["subject"]]
    else:
        lines = [f"{name}｜內部人轉讓申報{'（更正）' if e.get('revised') else ''}",
                 f"申報 {e['published']}｜{e.get('role') or '—'} {e.get('person') or ''}".rstrip(),
                 f"預定轉讓 {_shares_text(e.get('planned_shares'))}｜{e.get('method') or '—'}",
                 f"轉讓前 {_shares_text(e.get('holding_shares'))}→後 {_shares_text(e.get('after_shares'))}",
                 f"有效期間 {e.get('period') or '—'}"]
    return "\n".join(lines)


def chunk(texts, limit=4800):
    pages, current = [], ""
    for text in texts:
        piece = text if not current else "\n\n" + text
        if current and len(current) + len(piece) > limit:
            pages.append(current)
            current = text
        else:
            current += piece
    if current:
        pages.append(current)
    return [p[:limit] for p in pages]


RETRY_WINDOW_HOURS = 23  # LINE keeps a retry key for 24 hours after the first request
EVENTS_PER_PUSH = 50     # 5 carousels x 10 cards in one request


def _batch_key(batch):
    return "disclosures:batch:" + batch


def _cards_payload(items):
    """One push for up to EVENTS_PER_PUSH notices: one card each. Raises CardError."""
    from app.services import line_cards
    cards = []
    for _, text, event in items:
        cards.append(line_cards.disclosure_card(event) if event else line_cards.text_card(text))
    return line_cards.one_push(line_cards.flex(cards, f"股海燈塔｜重大訊息與申報 {len(items)} 則"))


def _plan_pages(fresh):
    """Split never-attempted rows into pushes. Cards first; a page whose cards do
    not fit falls back to text pages that each stay under the text limit, so no
    notice is cut off while every row is marked sent."""
    from app.services import line_cards
    pages = []
    for start in range(0, len(fresh), EVENTS_PER_PUSH):
        group = fresh[start:start + EVENTS_PER_PUSH]
        try:
            pages.append((group, _cards_payload(group)))
            continue
        except (line_cards.CardError, KeyError, TypeError, ValueError) as exc:
            print({"event": "line_card_fallback", "source": "disclosures", "reason": type(exc).__name__}, flush=True)
        page, size = [], 0
        for item in group:
            length = line_cards.text_units(item[1])
            if page and size + length + 2 > 4800:
                pages.append((page, line_cards.clip_text("\n\n".join(r[1] for r in page))))
                page, size = [], 0
            page.append(item)
            size += length + 2
        if page:
            pages.append((page, line_cards.clip_text("\n\n".join(r[1] for r in page))))
    return pages


def _push_batch(push, user, batch, payload):
    try:
        push(user, payload, batch)
        return True
    except Exception:
        return False


def _settle(ids, ok, max_attempts):
    with Session.begin() as s:
        for r in s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.id.in_(ids))).all():
            if ok:
                r.status = "sent"
            else:
                r.attempts += 1
                if r.attempts >= max_attempts:
                    r.status = "failed"


def _expire(ids):
    with Session.begin() as s:
        for r in s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.id.in_(ids))).all():
            r.status = "expired"


def send_pending(push, remaining, *, allowed=None, max_attempts=5, max_age_hours=48, now=None, before_page=None):
    """Push each user's pending rows as cards (or text pages) with stable retry keys.

    A page gets its batch id (= LINE retry key) only when quota is confirmed and
    it is about to be sent; its exact payload is stored under that id first.
    Pages already attempted are re-sent from that snapshot (or, for batches from
    before cards, as the same joined text), and only within 23 hours of the
    first attempt, while LINE still deduplicates the key. Rows never attempted
    can still be superseded by a newer revision. Rows for users no longer
    subscribed are dropped; rows older than max_age_hours expire instead of
    arriving as a stale burst.
    """
    from datetime import timedelta
    now = now or _utcnow()
    cutoff = now - timedelta(hours=max_age_hours)
    retry_cutoff = now - timedelta(hours=RETRY_WINDOW_HOURS)
    sent = failed = expired = dropped = 0
    with Session.begin() as s:
        pending = s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.status == "pending")).all()
        symbols = dict(s.execute(select(DisclosureEvent.id, DisclosureEvent.symbol).where(
            DisclosureEvent.id.in_([r.event_id for r in pending]))).all()) if pending else {}
        batches = {}
        for r in pending:
            if r.batch:
                # An attempted batch is retried whole or not at all: its retry key
                # is bound to the exact content and recipient (23-hour window below).
                batches.setdefault(r.batch, []).append(r)
                continue
            created = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)
            if created < cutoff:
                r.status, expired = "expired", expired + 1
            elif allowed is not None and not allowed(r.user, symbols.get(r.event_id)):
                r.status, dropped = "dropped", dropped + 1
        for members in batches.values():
            if allowed is not None and not all(allowed(r.user, symbols.get(r.event_id)) for r in members):
                # Sending the stored batch would include a notice the user no longer
                # follows; sending less under the same key is not allowed. Stop it.
                for r in members:
                    r.status = "dropped"
                dropped += len(members)
        users = sorted({r.user for r in pending if r.status == "pending"})

    def result(**extra):
        return {"sent": sent, "failed": failed, "expired": expired, "dropped": dropped, **extra}

    for user in users:
        with Session() as s:
            rows = s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.user == user,
                             DisclosureDelivery.status == "pending").order_by(DisclosureDelivery.id)).all()
            events = {e.id: e for e in s.scalars(select(DisclosureEvent).where(
                DisclosureEvent.id.in_([r.event_id for r in rows])))} if rows else {}
            attempted, fresh = {}, []
            for r in rows:
                created = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)
                if r.batch:
                    attempted.setdefault(r.batch, []).append((r.id, r.text, created))
                else:
                    event = events.get(r.event_id)
                    # The event row holds the latest revision only; use it when it is
                    # the revision this delivery was queued for, else the stored text.
                    payload = json.loads(event.payload) if event and event.revision == r.revision else None
                    fresh.append((r.id, r.text, payload))
        pages = []
        for batch, items in attempted.items():
            snapshot = get(_batch_key(batch))
            if snapshot:
                first = datetime.fromisoformat(snapshot["first_attempt_at"])
                payload = snapshot["payload"]
            else:  # batch from before cards: same joined text, timed from the oldest row
                first = min(created for _, _, created in items)
                payload = "\n\n".join(text for _, text, _ in items)[:4900]
            ids = [i for i, _, _ in items]
            if first < retry_cutoff:
                _expire(ids)
                expired += len(ids)
                continue
            pages.append((batch, ids, payload))
        pages += [(None, [i for i, _, _ in group], payload) for group, payload in _plan_pages(fresh)]
        for batch, ids, payload in pages:
            if remaining <= 5:
                return result(stopped="line_quota")
            if before_page:
                before_page()  # The worker re-checks its lease; raising stops before this page.
            if batch is None:
                batch = str(uuid.uuid4())
                # Snapshot first: a crash before the rows are tagged leaves only an
                # unused snapshot, never a tagged batch without its exact payload.
                put(_batch_key(batch), {"payload": payload, "first_attempt_at": now.isoformat()})
                with Session.begin() as s:
                    for r in s.scalars(select(DisclosureDelivery).where(
                            DisclosureDelivery.id.in_(ids))).all():
                        r.batch = batch
            ok = _push_batch(push, user, batch, payload)
            if ok:
                sent, remaining = sent + 1, remaining - 1
            else:
                failed += 1
            _settle(ids, ok, max_attempts)
    return result()


def recent(kind, symbol, limit=5):
    with Session() as s:
        rows = s.scalars(select(DisclosureEvent).where(DisclosureEvent.kind == kind, DisclosureEvent.symbol == symbol)
                         .order_by(DisclosureEvent.published.desc(), DisclosureEvent.id.desc()).limit(limit)).all()
        return [json.loads(r.payload) for r in rows]


def state_key(kind, market):
    return f"disclosures:state:{kind}:{market}"


def feed_state(kind, market):
    return get(state_key(kind, market), {}) or {}


def save_state(kind, market, **values):
    put(state_key(kind, market), {**feed_state(kind, market), **values})
