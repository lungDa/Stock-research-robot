"""Dedicated, tenant-scoped paper trading ledger; no live broker credentials."""
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import String, Numeric, Integer, ForeignKey, UniqueConstraint, CheckConstraint, DateTime, Boolean, Date, Index
from datetime import date
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base

def utcnow(): return datetime.now(timezone.utc)

class PaperAccount(Base):
    __tablename__ = "paper_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    initial_cash: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    cash: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    halted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (CheckConstraint("cash >= 0"),)

class PaperOrder(Base):
    __tablename__ = "paper_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), nullable=False, index=True)
    client_order_id: Mapped[str] = mapped_column(String(80), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("account_id", "client_order_id"),
                      CheckConstraint("quantity > 0"), CheckConstraint("price > 0"),
                      CheckConstraint("side IN ('BUY', 'SELL')"))

class PaperExecution(Base):
    __tablename__ = "paper_executions"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("paper_orders.id"), nullable=False, unique=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

class PaperOrderDetail(Base):
    """Immutable request identity and fees; additive table for existing ledgers."""
    __tablename__ = "paper_order_details"
    order_id: Mapped[int] = mapped_column(ForeignKey("paper_orders.id"), primary_key=True)
    asset_type: Mapped[str] = mapped_column(String(10), nullable=False)
    order_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    broker_fee: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    transaction_tax: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    net_cash: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)

class PaperPosition(Base):
    __tablename__ = "paper_positions"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_basis: Mapped[Decimal] = mapped_column(Numeric(20, 4), default=0, nullable=False)
    __table_args__ = (UniqueConstraint("account_id", "symbol"), CheckConstraint("quantity >= 0"),)

class PaperRiskLimit(Base):
    __tablename__ = "paper_risk_limits"
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), primary_key=True)
    max_order_value: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    max_position_value: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    __table_args__ = (CheckConstraint("max_order_value > 0"), CheckConstraint("max_position_value > 0"),)

class PaperAllocation(Base):
    __tablename__ = "paper_allocations"
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(30), primary_key=True)
    percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    __table_args__ = (CheckConstraint("percentage >= 0 AND percentage <= 100"),)

class PaperRiskRule(Base):
    """Day-trade limits checked before a planned simulated entry (additive table)."""
    __tablename__ = "paper_risk_rules"
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), primary_key=True)
    max_loss_per_trade: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    max_daily_loss: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    max_trades_per_day: Mapped[int] = mapped_column(Integer, nullable=False)
    min_reward_risk: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    cash_buffer_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    no_entries_before: Mapped[str] = mapped_column(String(5), nullable=False, default="09:05")
    no_entries_after: Mapped[str] = mapped_column(String(5), nullable=False, default="13:00")
    require_plan_for_buy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    __table_args__ = (CheckConstraint("max_loss_per_trade > 0"), CheckConstraint("max_daily_loss > 0"),
                      CheckConstraint("max_trades_per_day > 0"), CheckConstraint("min_reward_risk >= 0"),
                      CheckConstraint("cash_buffer_pct >= 0 AND cash_buffer_pct < 100"),)

class PaperTradePlan(Base):
    """A sized, risk-checked entry. Only PASS plans are stored; execution re-checks."""
    __tablename__ = "paper_trade_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), nullable=False, index=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(10), nullable=False)
    order_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    entry: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    stop: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    target: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    max_loss: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    net_reward_risk: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="PLANNED")
    order_id: Mapped[int | None] = mapped_column(ForeignKey("paper_orders.id"), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (CheckConstraint("quantity > 0"), CheckConstraint("stop < entry"),
                      CheckConstraint("target > entry"),
                      CheckConstraint("status IN ('PLANNED','EXECUTED')"),
                      CheckConstraint("status = 'PLANNED' OR order_id IS NOT NULL"),
                      Index("ix_paper_plan_account_day_status", "account_id", "trade_date", "status"),)

class PaperRealizedPnl(Base):
    """Realised P&L of each simulated sell, after fees and tax (additive table)."""
    __tablename__ = "paper_realized_pnl"
    order_id: Mapped[int] = mapped_column(ForeignKey("paper_orders.id"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    realized: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    __table_args__ = (Index("ix_paper_realized_account_day", "account_id", "trade_date"),)
