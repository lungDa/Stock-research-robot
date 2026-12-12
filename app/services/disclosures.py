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
import unicodedata
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, Index, select
from sqlalchemy.exc import IntegrityError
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


def _time(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits or len(digits) > 6:
        return ""
    digits = digits.zfill(6)
    hh, mm = int(digits[:2]), int(digits[2:4])
    return f"{hh:02d}:{mm:02d}" if hh < 24 and mm < 60 else ""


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
    at = _time(_pick(row, "發言時間"))
    clause = _pick(row, "符合條款")
    body = _pick(row, "說明")
    symbol = f"{code}.{market}"
    return {"kind": "material", "market": market, "symbol": symbol,
            "name": _pick(row, "公司名稱", "CompanyName"),
            "event_key": _hash("material", market, code, day, at, subject),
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
    return {"kind": "insider", "market": market, "symbol": f"{code}.{market}",
            "name": _pick(row, "公司名稱", "CompanyName"),
            "event_key": _hash("insider", market, code, day, role, person, method, str(planned), period),
            "revision": _hash(str(holding), str(after), str(trust), _pick(row, "受讓人")),
            "published": day, "role": role, "person": person, "method": method,
            "planned_shares": planned, "trust_shares": trust, "holding_shares": holding,
            "after_shares": after, "period": period, "transferee": _pick(row, "受讓人"),
            "daily_max": _shares(_pick(row, "每日於盤中交易最大得轉讓股數"))}


PARSERS = {"material": parse_material, "insider": parse_insider}


def fetch(kind, market, loader=None):
    """Return (parsed events, complete flag). Blank TPEx placeholder rows mean no filings."""
    from app.providers.bounded_http import fetch_json
    url = FEEDS[(kind, market)]
    try:
        payload = (loader or (lambda u: fetch_json(u, max_bytes=MAX_BYTES, seconds=20, array=True)))(url)
    except Exception as exc:  # the empty-array case raises too; keep it distinct from real failures
        if "沒有取得完整市場紀錄" in str(exc):
            return [], True
        raise
    rows = payload.get("records", []) if isinstance(payload, dict) else payload
    events = [e for e in (PARSERS[kind](r, market) for r in rows if isinstance(r, dict)) if e]
    blanks = sum(1 for r in rows if isinstance(r, dict) and not _pick(r, "公司代號", "SecuritiesCompanyCode"))
    malformed = len(rows) - len(events) - blanks
    if malformed > max(2, len(rows) // 10):
        raise ValueError(f"{kind}/{market} 欄位格式異常：{malformed}/{len(rows)} 筆無法解析")
    complete = payload.get("complete", True) if isinstance(payload, dict) else True
    return events, complete


def ingest(events, *, baseline=False):
    """Insert new events and new revisions; return the stored rows that need delivery."""
    fresh = []
    with Session.begin() as s:
        for e in events:
            row = s.scalar(select(DisclosureEvent).where(DisclosureEvent.kind == e["kind"],
                                                         DisclosureEvent.event_key == e["event_key"]))
            if row is None:
                row = DisclosureEvent(kind=e["kind"], market=e["market"], symbol=e["symbol"],
                                      event_key=e["event_key"], revision=e["revision"], published=e["published"],
                                      payload=json.dumps(e, ensure_ascii=False), baseline=int(baseline))
                s.add(row)
                try:
                    with s.begin_nested():
                        s.flush()
                except IntegrityError:
                    continue
                if not baseline:
                    fresh.append(row.id)
            elif row.revision != e["revision"]:
                row.revision = e["revision"]
                row.payload = json.dumps({**e, "revised": True}, ensure_ascii=False)
                row.updated_at = _utcnow()
                if not baseline:
                    fresh.append(row.id)
    return fresh


def queue(event_ids, recipients):
    """recipients: {user: set(symbols)}. One pending row per user and revision."""
    queued = 0
    with Session.begin() as s:
        for event in s.scalars(select(DisclosureEvent).where(DisclosureEvent.id.in_(event_ids))).all():
            for user, symbols in recipients.items():
                if event.symbol not in symbols:
                    continue
                exists = s.scalar(select(DisclosureDelivery.id).where(
                    DisclosureDelivery.user == user, DisclosureDelivery.event_id == event.id,
                    DisclosureDelivery.revision == event.revision))
                if exists is None:
                    s.add(DisclosureDelivery(user=user, event_id=event.id, revision=event.revision))
                    queued += 1
    return queued


def _shares_text(n):
    if n is None:
        return "—"
    return f"{n:,} 股（{n / 1000:,.0f} 張）" if n >= 1000 else f"{n:,} 股"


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


def send_pending(push, remaining, *, max_attempts=5):
    """Group each user's pending rows into pages, give each page a stable retry key, push."""
    sent = failed = 0
    with Session() as s:
        users = sorted(set(s.scalars(select(DisclosureDelivery.user).where(DisclosureDelivery.status == "pending"))))
    for user in users:
        with Session.begin() as s:
            rows = s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.user == user,
                             DisclosureDelivery.status == "pending").order_by(DisclosureDelivery.id)).all()
            unbatched = [r for r in rows if r.batch is None]
            if unbatched:
                events = {e.id: json.loads(e.payload) for e in s.scalars(select(DisclosureEvent).where(
                    DisclosureEvent.id.in_([r.event_id for r in unbatched]))).all()}
                texts = [(r, format_event(events[r.event_id])) for r in unbatched if r.event_id in events]
                page, size = str(uuid.uuid4()), 0
                for r, text in texts:
                    if size and size + len(text) + 2 > 4800:
                        page, size = str(uuid.uuid4()), 0
                    r.batch, size = page, size + len(text) + 2
            batches = {}
            for r in rows:
                batches.setdefault(r.batch, []).append(r.id)
        for batch, ids in batches.items():
            if remaining <= 5:
                return {"sent": sent, "failed": failed, "stopped": "line_quota"}
            with Session() as s:
                rows = s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.id.in_(ids))
                                 .order_by(DisclosureDelivery.id)).all()
                events = {e.id: json.loads(e.payload) for e in s.scalars(select(DisclosureEvent).where(
                    DisclosureEvent.id.in_([r.event_id for r in rows]))).all()}
                text = "\n\n".join(format_event(events[r.event_id]) for r in rows if r.event_id in events)[:4900]
            try:
                push(user, text, batch)
                status, sent, remaining = "sent", sent + 1, remaining - 1
            except Exception:
                status, failed = None, failed + 1
            with Session.begin() as s:
                for r in s.scalars(select(DisclosureDelivery).where(DisclosureDelivery.id.in_(ids))).all():
                    if status:
                        r.status = status
                    else:
                        r.attempts += 1
                        if r.attempts >= max_attempts:
                            r.status = "failed"
    return {"sent": sent, "failed": failed}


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
