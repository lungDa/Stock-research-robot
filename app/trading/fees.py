"""Per-user simulation fee settings. Percentages are decimals, not percentages.
Trading-tax rates are configurable assumptions; check current exchange rules.
"""
from decimal import Decimal
from sqlalchemy import String, Numeric, ForeignKey, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base

from app.trading.fee_model import (
    STANDARD_BROKER_RATE, DEFAULT_MINIMUM_FEE, STOCK_SELL_TAX, ETF_SELL_TAX, fee_breakdown,
)

class PaperFeeSetting(Base):
    __tablename__ = "paper_fee_settings"
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="STANDARD")
    discount: Mapped[Decimal] = mapped_column(Numeric(6, 4), nullable=False, default=Decimal("1"))
    minimum_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False, default=DEFAULT_MINIMUM_FEE)
    __table_args__ = (
        CheckConstraint("mode IN ('STANDARD','CUSTOM')"),
        CheckConstraint("discount > 0 AND discount <= 1"),
        CheckConstraint("minimum_fee >= 0"),
    )
