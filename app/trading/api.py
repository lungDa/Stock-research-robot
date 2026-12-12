"""Authenticated simulation-only API. No live broker routes."""
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.api.security import current_user
from app.trading.paper import (create_account, execute, snapshot, halt, update_fee_settings, PaperTradeRejected,
                               risk_rules, update_risk_rules, plan_trade, execute_plan)

router = APIRouter(prefix="/paper", tags=["paper trading"])

class AccountInput(BaseModel):
    starting_cash: Decimal = Field(default=Decimal("1000000"), gt=0, le=100000000)

class OrderInput(BaseModel):
    client_order_id: str = Field(min_length=1, max_length=80)
    symbol: str = Field(min_length=4, max_length=30)
    side: str = Field(pattern=r"^(BUY|SELL)$")
    quantity: int = Field(gt=0, le=1000000)
    price: Decimal = Field(gt=0)
    asset_type: str = Field(default="STOCK", pattern=r"^(STOCK|ETF)$")
    order_mode: str = Field(default="REGULAR", pattern=r"^(REGULAR|ODD_LOT|AFTER_HOURS|DAY_TRADE)$")

class FeeInput(BaseModel):
    mode: str = Field(pattern=r"^(STANDARD|CUSTOM)$")
    discount: Decimal = Field(default=Decimal("1"), gt=0, le=1)
    minimum_fee: Decimal = Field(default=Decimal("20"), ge=0, le=10000)

class RiskRuleInput(BaseModel):
    max_loss_per_trade: Decimal | None = Field(default=None, gt=0, le=100000000, decimal_places=2)
    max_daily_loss: Decimal | None = Field(default=None, gt=0, le=100000000, decimal_places=2)
    max_trades_per_day: int | None = Field(default=None, ge=1, le=50)
    min_reward_risk: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)
    cash_buffer_pct: Decimal | None = Field(default=None, ge=0, lt=100, decimal_places=2)
    require_plan_for_buy: bool | None = None
    no_entries_before: str | None = Field(default=None, pattern=r"^[0-2][0-9]:[0-5][0-9]$")
    no_entries_after: str | None = Field(default=None, pattern=r"^[0-2][0-9]:[0-5][0-9]$")

class PlanInput(BaseModel):
    symbol: str = Field(min_length=4, max_length=30)
    entry: Decimal = Field(gt=0, decimal_places=2)
    stop: Decimal = Field(gt=0, decimal_places=2)
    target: Decimal = Field(gt=0, decimal_places=2)
    asset_type: str = Field(default="STOCK", pattern=r"^(STOCK|ETF)$")
    order_mode: str = Field(default="REGULAR", pattern=r"^(REGULAR|ODD_LOT|DAY_TRADE)$")

def reject(exc):
    raise HTTPException(status_code=400, detail=str(exc))

@router.post("/account", status_code=201)
def open_account(body: AccountInput, user=Depends(current_user)):
    try:
        return {"account_id": create_account(user, body.starting_cash), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.get("/account")
def account(user=Depends(current_user)):
    try:
        return {**snapshot(user), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.post("/orders")
def place_order(body: OrderInput, user=Depends(current_user)):
    try:
        result = execute(user, body.client_order_id, body.symbol, body.side,
                         body.quantity, body.price, body.asset_type, body.order_mode)
        return {**result, "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.post("/halt")
def emergency_stop(user=Depends(current_user)):
    try:
        halt(user)
        return {"halted": True, "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.put("/fees")
def set_fees(body: FeeInput, user=Depends(current_user)):
    try:
        return {**update_fee_settings(user, body.mode, body.discount, body.minimum_fee),
                "mode_type": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.get("/risk-rules")
def get_risk_rules(user=Depends(current_user)):
    try:
        return {**risk_rules(user), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.put("/risk-rules")
def set_risk_rules(body: RiskRuleInput, user=Depends(current_user)):
    try:
        return {**update_risk_rules(user, **body.model_dump(exclude_none=True)), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.post("/plans")
def create_plan(body: PlanInput, user=Depends(current_user)):
    """Size from the stop and run the PASS/BLOCK gate. Places nothing."""
    try:
        return {**plan_trade(user, body.symbol, body.entry, body.stop, body.target,
                             body.asset_type, body.order_mode), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)

@router.post("/plans/{plan_id}/execute")
def run_plan(plan_id: int, user=Depends(current_user)):
    try:
        return {**execute_plan(user, plan_id), "mode": "PAPER"}
    except PaperTradeRejected as exc:
        reject(exc)
